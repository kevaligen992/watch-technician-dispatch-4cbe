"""Tests for the watch dispatch adjudication subsystem.

Covers the six required invariants:

1. The dispatch entry returns the actually adopted recommendation combination.
2. The verdict sheet lets auditors verify every layer's destination, basis,
   and the final dispatch result inside the hash-chained ledger.
3. Multi-layer hits are checked with each layer's risk score and timing
   deviation; crossing layers return to ``control_baseline``.
4. Cascade rollback is decided through combination-bound safety attestations so
   independent reliable layers are not stopped while original-combo-only
   conclusions trigger precise dependent rollback.
5. A config update mid-dispatch rejects the not-yet-recorded old combo at the
   atomic commit point (and the pipeline recomputes under the new config).
6. Retrying the same normalized request id returns the original verdict sheet
   without adding a ledger record.
"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from watch_calib_ab.cli import dispatch_cli
from watch_calib_ab.dispatch_adjudicator import (
    BASELINE_EXP_ID,
    DISPOSITION_CASCADE_ROLLBACK,
    DISPOSITION_GUARDRAIL_ROLLBACK,
    DISPOSITION_KEPT,
    DispatchAdjudicatorService,
    DispatchAdjudicationPolicy,
    CascadeBinding,
)
from watch_calib_ab.exp_wal_store import DispatchConfigConflictError
from watch_calib_ab.pipeline import WatchCalibPipeline
from watch_calib_ab.server import WatchCalibHttpServer


CHRONO_REQUEST = {
    "request_id": "REQ-ADJ-CHRONO",
    "dispatcher_id": "DISP-ADJ-01",
    "caliber_raw": "ETA-7750 Valjoux",
    "complication": "chronograph",
    "timestamp": "2026-06-15T06:30:00Z",
    "risk_logits": [1.9, 0.2, -1.1],
    "rate_error_sec_day": 2.1,
    "rework_days": 14.5,
}

THREE_HAND_REQUEST = {
    "request_id": "REQ-ADJ-THREE",
    "dispatcher_id": "DISP-ADJ-02",
    "caliber_raw": "Cal.3235",
    "complication": "three_hand_date",
    "timestamp": "2026-06-15T14:30:00+08:00",
    "risk_logits": [2.2, 0.1, -1.2],
    "rate_error_sec_day": 1.8,
    "rework_days": 13.0,
}


def layer_rows(result: dict) -> dict[str, dict]:
    return {row["layer_id"]: row for row in result["adjudication"]["layers"]}


class TestAdoptedComboAndVerdictSheet(unittest.TestCase):
    """Requirements 1 & 2: adopted combo output and auditable verdict sheet."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.pipe = WatchCalibPipeline(db_path=self.tmp / "adj_base.sqlite3")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_assign_returns_actual_adopted_combo_with_full_audit_sheet(self) -> None:
        result = self.pipe.assign_dispatch(dict(CHRONO_REQUEST))

        self.assertEqual(result["status"], "ASSIGNED")
        self.assertEqual(result["adjudication_status"], "ADOPTED")
        self.assertFalse(result["idempotent_replay"])

        # Requirement 1: the entry exposes the actually adopted combination under
        # the canonical key and common aliases.
        combo = result["recommended_combo"]
        self.assertEqual(len(combo), 3)
        self.assertEqual([item["layer_id"] for item in combo], [
            "layer_chronograph_train",
            "layer_ranker_ortho",
            "layer_sla_penalty_ortho",
        ])
        for item in combo:
            self.assertIn(item["adopted_exp_id"], {
                "exp_chrono_bench_v2",
                "exp_caliber_skill_rank_v3",
                "exp_turnaround_sla_v1",
                BASELINE_EXP_ID,
            })
            self.assertTrue(item["adopted_arm"])
            self.assertIn("disposition", item)
        self.assertEqual(result["adopted_combo"], combo)
        self.assertEqual(result["combo"], combo)
        self.assertEqual(len(result["final_combo"]), 3)

        # Requirement 2: the verdict sheet carries per-layer destination/basis.
        sheet = result["adjudication"]
        self.assertEqual(sheet["schema_version"], 1)
        self.assertTrue(sheet["adjudication_id"].startswith("adj_"))
        self.assertEqual(sheet["request_id"], "REQ-ADJ-CHRONO")
        self.assertEqual(sheet["config_version"], 1)
        self.assertTrue(sheet["config_hash"])
        self.assertIs(result["adjudication_sheet"], sheet)
        self.assertIs(result["verdict_sheet"], sheet)
        self.assertIs(result["dispatch_verdict"], sheet)

        rows = sheet["layers"]
        self.assertEqual(len(rows), 3)
        for row in rows:
            self.assertEqual(row["disposition"], DISPOSITION_KEPT)
            self.assertEqual(row["adopted_exp_id"], row["selected_exp_id"])
            self.assertIn("->", row["destination"])
            self.assertIsNotNone(row["guardrail"])
            codes = {check["code"] for check in row["guardrail"]["checks"]}
            self.assertIn("LAYER_RISK_SCORE_LIMIT", codes)
            self.assertIn("TIMING_DEVIATION_LIMIT", codes)
            # Basis records the numeric evidence and thresholds.
            risk_check = next(c for c in row["guardrail"]["checks"]
                              if c["code"] == "LAYER_RISK_SCORE_LIMIT")
            self.assertIsInstance(risk_check["value"], float)
            self.assertEqual(risk_check["threshold"], 0.8)
            timing_check = next(c for c in row["guardrail"]["checks"]
                                if c["code"] == "TIMING_DEVIATION_LIMIT")
            self.assertEqual(timing_check["threshold"], 6.0)
            self.assertGreaterEqual(len(row["basis"]), 2)

        # Final dispatch result is explicit and consistent with the primary layer.
        final = sheet["final_dispatch"]
        self.assertEqual(final["primary_layer_id"], "layer_chronograph_train")
        self.assertEqual(final["dispatch_exp_id"], final["primary_exp_id"])
        self.assertEqual(final["dispatch_arm"], final["primary_arm"])
        self.assertEqual(final["adopted_layer_count"], 3)
        self.assertEqual(final["rolled_back_layer_count"], 0)
        self.assertEqual(result["final_arm"], final["primary_arm"])
        self.assertEqual(result["adopted_winner_exp_id"], final["primary_exp_id"])

        # The sheet is persisted as exactly one hash-chained adjudication voucher.
        entry = result["ledger_entry"]
        self.assertEqual(entry["event_kind"], "DISPATCH_ADJUDICATION")
        self.assertEqual(entry["request_id"], "REQ-ADJ-CHRONO")
        self.assertEqual(entry["config_hash"], sheet["config_hash"])
        payload = entry["payload"]
        self.assertIn("adjudication", payload)
        self.assertEqual(payload["adjudication"]["adjudication_id"], sheet["adjudication_id"])
        self.assertEqual([c["layer_id"] for c in payload["recommended_combo"]],
                         [r["layer_id"] for r in rows])
        self.assertTrue(self.pipe.ledger.verify_integrity().valid)

        # The ledger export contains the verdict document and stays chain-valid.
        export_path = self.tmp / "adj_export.json"
        receipt = self.pipe.ledger.export_atomic_json(export_path)
        self.assertTrue(receipt.chain_valid)
        exported = json.loads(export_path.read_text(encoding="utf-8"))
        self.assertEqual(len(exported["entries"]), 1)
        self.assertEqual(exported["checked_entries"], 1)
        self.assertIn("DISPATCH_ADJUDICATION", [e["event_kind"] for e in exported["entries"]])

    def test_baseline_fallback_request_still_produces_sheet(self) -> None:
        # Exactly on the half-open end boundary of every seeded window.
        req = dict(THREE_HAND_REQUEST)
        req["request_id"] = "REQ-ADJ-BOUNDARY"
        req["timestamp"] = "2027-01-01T00:00:00Z"
        result = self.pipe.assign_dispatch(req)
        sheet = result["adjudication"]
        self.assertEqual(len(sheet["layers"]), 1)
        row = sheet["layers"][0]
        self.assertEqual(row["layer_id"], "baseline_fallback")
        self.assertEqual(row["disposition"], "BASELINE_FALLBACK")
        self.assertEqual(row["adopted_exp_id"], BASELINE_EXP_ID)
        self.assertEqual(result["recommended_combo"][0]["disposition"], "BASELINE_FALLBACK")
        self.assertTrue(self.pipe.ledger.verify_integrity().valid)


class TestPerLayerGuardrails(unittest.TestCase):
    """Requirement 3: per-layer risk score + timing deviation guardrails."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.pipe = WatchCalibPipeline(db_path=self.tmp / "guard.sqlite3")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _assign(self, request_id: str, signals: dict, bindings: list | None = None) -> dict:
        req = dict(THREE_HAND_REQUEST)
        req["request_id"] = request_id
        req["layer_risks"] = signals
        # Isolate per-layer behavior from the shipped cascade bindings.
        req["cascade_bindings"] = bindings if bindings is not None else []
        return self.pipe.assign_dispatch(req)

    def test_high_risk_layer_returns_to_baseline_other_layer_kept(self) -> None:
        result = self._assign(
            "REQ-GUARD-RISK",
            {
                "layer_sla_penalty_ortho": {"risk_score": 0.95, "rate_error_sec_day": 1.2},
                "layer_ranker_ortho": {"risk_score": 0.12, "rate_error_sec_day": 1.8},
            },
        )
        self.assertEqual(result["status"], "BREAKER_FALLBACK")
        rows = layer_rows(result)
        sla = rows["layer_sla_penalty_ortho"]
        ranker = rows["layer_ranker_ortho"]

        self.assertEqual(sla["disposition"], DISPOSITION_GUARDRAIL_ROLLBACK)
        self.assertEqual(sla["adopted_exp_id"], BASELINE_EXP_ID)
        self.assertEqual(sla["adopted_arm"], BASELINE_EXP_ID)
        self.assertTrue(sla["rolled_back"])
        self.assertIn("LAYER_RISK_SCORE_EXCEEDED", sla["reasons"])
        risk_check = next(c for c in sla["guardrail"]["checks"]
                         if c["code"] == "LAYER_RISK_SCORE_LIMIT")
        self.assertTrue(risk_check["breached"])
        self.assertEqual(risk_check["value"], 0.95)

        self.assertEqual(ranker["disposition"], DISPOSITION_KEPT)
        self.assertEqual(ranker["adopted_exp_id"], "exp_caliber_skill_rank_v3")
        self.assertFalse(ranker["rolled_back"])
        self.assertFalse(any(
            c["breached"] for c in ranker["guardrail"]["checks"]
            if c["code"] == "LAYER_RISK_SCORE_LIMIT"
        ))

        plan = result["cascade_plan"]
        self.assertEqual(plan["direct_rollback_layer_ids"], ["layer_sla_penalty_ortho"])
        self.assertEqual(plan["cascade_rollback_layer_ids"], [])
        self.assertIn("layer_ranker_ortho", plan["kept_layer_ids"])

    def test_timing_deviation_breach_rolls_that_layer(self) -> None:
        result = self._assign(
            "REQ-GUARD-TIMING",
            {
                "layer_ranker_ortho": {"risk_score": 0.2, "rate_error_sec_day": 8.4},
                "layer_sla_penalty_ortho": {"risk_score": 0.2, "rate_error_sec_day": 1.5},
            },
        )
        rows = layer_rows(result)
        ranker = rows["layer_ranker_ortho"]
        sla = rows["layer_sla_penalty_ortho"]
        self.assertEqual(ranker["disposition"], DISPOSITION_GUARDRAIL_ROLLBACK)
        self.assertEqual(ranker["adopted_exp_id"], BASELINE_EXP_ID)
        self.assertIn("LAYER_TIMING_DEVIATION_EXCEEDED", ranker["reasons"])
        timing = next(c for c in ranker["guardrail"]["checks"]
                     if c["code"] == "TIMING_DEVIATION_LIMIT")
        self.assertTrue(timing["breached"])
        self.assertGreater(timing["value"], timing["threshold"])
        self.assertEqual(sla["disposition"], DISPOSITION_KEPT)

    def test_risk_threshold_is_strict_and_boundary_passes(self) -> None:
        result = self._assign(
            "REQ-GUARD-BOUND",
            {
                "layer_ranker_ortho": {"risk_score": 0.8, "rate_error_sec_day": 1.0},
                "layer_sla_penalty_ortho": {"risk_score": 0.8, "rate_error_sec_day": 1.0},
            },
        )
        for row in result["adjudication"]["layers"]:
            self.assertEqual(row["disposition"], DISPOSITION_KEPT, row["layer_id"])

    def test_per_layer_rework_cap_and_uplift_checks(self) -> None:
        result = self._assign(
            "REQ-GUARD-REWORK",
            {
                "layer_ranker_ortho": {
                    "risk_score": 0.1,
                    "rate_error_sec_day": 1.0,
                    "sample_size": 120,
                    "rework_count": 20,  # 0.1667 > 0.065 cap and > 0.02 uplift
                },
                "layer_sla_penalty_ortho": {"risk_score": 0.1, "rate_error_sec_day": 1.0},
            },
        )
        ranker = layer_rows(result)["layer_ranker_ortho"]
        self.assertEqual(ranker["disposition"], DISPOSITION_GUARDRAIL_ROLLBACK)
        self.assertIn("LAYER_REWORK_CAP_BREACHED", ranker["reasons"])
        self.assertIn("LAYER_REWORK_UPLIFT_EXCEEDED", ranker["reasons"])


class TestCascadeRollback(unittest.TestCase):
    """Requirement 4: precise system-decided cascade scope."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.pipe = WatchCalibPipeline(db_path=self.tmp / "cascade.sqlite3")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_original_combo_only_binding_cascades_only_bound_dependents(self) -> None:
        req = dict(CHRONO_REQUEST)
        req["request_id"] = "REQ-CASCADE-PRECISE"
        req["layer_risks"] = {
            "layer_sla_penalty_ortho": {"risk_score": 0.97, "rate_error_sec_day": 2.0},
            "layer_ranker_ortho": {"risk_score": 0.22, "rate_error_sec_day": 1.8},
            "layer_chronograph_train": {"risk_score": 0.31, "rate_error_sec_day": 2.2},
        }
        req["cascade_bindings"] = [
            {
                "binding_id": "BIND_RANKER_SLA",
                "layer_ids": ["layer_ranker_ortho", "layer_sla_penalty_ortho"],
                "cascade_targets": "bound_remaining",
                "recompute_after_rollback": False,
                "reason": "joint safety attestation only valid for original combo",
            }
        ]
        result = self.pipe.assign_dispatch(req)
        self.assertEqual(result["adjudication_status"], "CASCADE_ADJUSTED")
        rows = layer_rows(result)

        sla = rows["layer_sla_penalty_ortho"]
        ranker = rows["layer_ranker_ortho"]
        chrono = rows["layer_chronograph_train"]

        # The anomalous layer is directly rolled back by its own guardrail.
        self.assertEqual(sla["disposition"], DISPOSITION_GUARDRAIL_ROLLBACK)
        self.assertEqual(sla["adopted_exp_id"], BASELINE_EXP_ID)
        # The bound dependent whose safety conclusion was combo-pinned cascades.
        self.assertEqual(ranker["disposition"], DISPOSITION_CASCADE_ROLLBACK)
        self.assertEqual(ranker["adopted_exp_id"], BASELINE_EXP_ID)
        self.assertTrue(ranker["cascade_rolled_back"])
        self.assertEqual(ranker["cascade"]["binding_id"], "BIND_RANKER_SLA")
        self.assertEqual(ranker["cascade"]["triggered_by_layer_ids"], ["layer_sla_penalty_ortho"])
        self.assertIn("CASCADE_COMBO_SAFETY_INVALIDATED", ranker["reasons"])
        # The unbound, still-reliable mutex layer must keep its recommendation
        # (its bucket arm is preserved whether it drew treatment or control).
        self.assertEqual(chrono["disposition"], DISPOSITION_KEPT)
        self.assertEqual(chrono["adopted_exp_id"], "exp_chrono_bench_v2")
        self.assertEqual(chrono["adopted_arm"], chrono["selected_arm"])

        plan = result["cascade_plan"]
        self.assertEqual(plan["direct_rollback_layer_ids"], ["layer_sla_penalty_ortho"])
        self.assertEqual(plan["cascade_rollback_layer_ids"], ["layer_ranker_ortho"])
        self.assertEqual(plan["kept_layer_ids"], ["layer_chronograph_train"])

        binding_att = next(
            a for a in result["attestations"] if a.get("binding_id") == "BIND_RANKER_SLA"
        )
        self.assertEqual(binding_att["verdict"], "INVALIDATED")
        self.assertEqual(binding_att["invalidated_by_layer_ids"], ["layer_sla_penalty_ortho"])
        self.assertEqual(binding_att["cascade_layer_ids"], ["layer_ranker_ortho"])

        # Final dispatch still routes the healthy primary specialist layer.
        self.assertEqual(result["final_dispatch"]["primary_exp_id"], "exp_chrono_bench_v2")
        self.assertFalse(result["final_dispatch"]["all_baseline"])
        self.assertTrue(self.pipe.ledger.verify_integrity().valid)

    def test_recomputable_binding_passing_after_rollback_keeps_dependent(self) -> None:
        req = dict(CHRONO_REQUEST)
        req["request_id"] = "REQ-CASCADE-RECOMPUTE"
        req["layer_risks"] = {
            "layer_sla_penalty_ortho": {"risk_score": 0.97, "rate_error_sec_day": 2.0},
            "layer_ranker_ortho": {"risk_score": 0.2, "rate_error_sec_day": 1.8},
        }
        req["cascade_bindings"] = [
            {
                "binding_id": "BIND_RECOMPUTE",
                "layer_ids": ["layer_ranker_ortho", "layer_sla_penalty_ortho"],
                "cascade_targets": "bound_remaining",
                "recompute_after_rollback": True,
            }
        ]
        result = self.pipe.assign_dispatch(req)
        rows = layer_rows(result)
        self.assertEqual(rows["layer_sla_penalty_ortho"]["disposition"], DISPOSITION_GUARDRAIL_ROLLBACK)
        # Fresh gate over the replacement composition still passes: system keeps ranker.
        self.assertEqual(rows["layer_ranker_ortho"]["disposition"], DISPOSITION_KEPT)
        att = next(a for a in result["attestations"] if a.get("binding_id") == "BIND_RECOMPUTE")
        self.assertEqual(att["verdict"], "RECOMPUTED_PASS")
        self.assertEqual(att["cascade_layer_ids"], [])
        self.assertEqual(result["cascade_plan"]["cascade_rollback_layer_ids"], [])

    def test_shipped_config_bindings_cascade_full_chrono_set(self) -> None:
        # No inline bindings: the policy's chrono joint-safety binding applies.
        req = dict(CHRONO_REQUEST)
        req["request_id"] = "REQ-CASCADE-DEFAULT"
        req["layer_risks"] = {
            "layer_chronograph_train": {"risk_score": 0.99, "rate_error_sec_day": 2.0},
        }
        result = self.pipe.assign_dispatch(req)
        rows = layer_rows(result)
        self.assertEqual(rows["layer_chronograph_train"]["disposition"], DISPOSITION_GUARDRAIL_ROLLBACK)
        self.assertEqual(rows["layer_ranker_ortho"]["disposition"], DISPOSITION_CASCADE_ROLLBACK)
        self.assertEqual(rows["layer_sla_penalty_ortho"]["disposition"], DISPOSITION_CASCADE_ROLLBACK)
        self.assertEqual(result["adjudication_status"], "ALL_BASELINE")

    def test_direct_service_cascade_is_order_independent(self) -> None:
        policy = DispatchAdjudicationPolicy(cascade_bindings=())
        svc = DispatchAdjudicatorService(policy=policy)
        pipe = WatchCalibPipeline(db_path=self.tmp / "order.sqlite3")
        routed = pipe.router.route_request(
            dict(CHRONO_REQUEST, request_id="REQ-ORDER-1"),
            layers=pipe.layers_cfg["layers"],
            experiments=pipe.layers_cfg["experiments"],
            config_hash="cfg-order",
        )
        candidates = [
            {"exp_id": s.exp_id, "layer_id": s.layer_id, "layer_mode": s.layer_mode,
             "mutex_domain": s.mutex_domain, "assigned_arm": s.assigned_arm,
             "bucket_id": s.bucket_id, "priority_rank": s.priority_rank,
             "layer_weight": s.layer_weight, "status": "ACTIVE"}
            for s in routed.active_slots
        ]
        mat_a = pipe.matrix.arbitrate(list(reversed(candidates)), config_hash="cfg-order")
        mat_b = pipe.matrix.arbitrate(candidates, config_hash="cfg-order")
        adj_a = svc.adjudicate(routed=routed, matrix=mat_a, config_version=1,
                               config_hash="cfg-order", raw_payload=dict(CHRONO_REQUEST))
        adj_b = svc.adjudicate(routed=routed, matrix=mat_b, config_version=1,
                               config_hash="cfg-order", raw_payload=dict(CHRONO_REQUEST))
        self.assertEqual(adj_a.original_combo_hash, adj_b.original_combo_hash)
        self.assertEqual([r.layer_id for r in adj_a.layers], [r.layer_id for r in adj_b.layers])


class TestIdempotentRetry(unittest.TestCase):
    """Requirement 6: same dispatch retry returns the original verdict sheet."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = self.tmp / "idem.sqlite3"
        self.pipe = WatchCalibPipeline(db_path=self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_retry_returns_original_sheet_without_new_record(self) -> None:
        req = dict(THREE_HAND_REQUEST, request_id="REQ-IDEM-1")
        first = self.pipe.assign_dispatch(req)
        first_id = first["adjudication"]["adjudication_id"]
        first_entry_id = first["ledger_entry"]["entry_id"]
        first_seq = first["ledger_entry"]["seq"]

        # Retry with a materially different payload: the original verdict wins.
        retry_req = dict(req)
        retry_req["risk_logits"] = [500.0, 499.0, -500.0]
        retry_req["rate_error_sec_day"] = 99.0
        retry_req["layer_risks"] = {"layer_ranker_ortho": {"risk_score": 0.99}}
        second = self.pipe.assign_dispatch(retry_req)

        self.assertTrue(second["idempotent_replay"])
        self.assertFalse(first["idempotent_replay"])
        self.assertEqual(second["adjudication"]["adjudication_id"], first_id)
        self.assertEqual(second["ledger_entry"]["entry_id"], first_entry_id)
        self.assertEqual(second["ledger_entry"]["seq"], first_seq)
        # The retried response is the ORIGINAL healthy verdict, not the mutated one.
        self.assertEqual(second["adjudication"]["decision_status"], first["adjudication"]["decision_status"])
        self.assertEqual(second["final_arm"], first["final_arm"])

        entries = self.pipe.ledger.list_entries(limit=500)
        self.assertEqual(len(entries), 1)
        self.assertEqual([e.request_id for e in entries], ["REQ-IDEM-1"])
        self.assertTrue(self.pipe.ledger.verify_integrity().valid)

        fetched = self.pipe.get_adjudication("REQ-IDEM-1")
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched["adjudication"]["adjudication_id"], first_id)
        self.assertEqual(fetched["ledger_entry_id"], first_entry_id)

        # A different request id still creates its own sheet.
        other = self.pipe.assign_dispatch(dict(THREE_HAND_REQUEST, request_id="REQ-IDEM-2"))
        self.assertFalse(other["idempotent_replay"])
        self.assertEqual(len(self.pipe.ledger.list_entries(limit=500)), 2)

    def test_cli_retry_same_db_returns_same_verdict(self) -> None:
        db = str(self.db)
        common = ["--db-path", db, "assign", "--request-id", "REQ-CLI-IDEM",
                  "--dispatcher", "DISP-CLI", "--caliber", "ETA-2824-2",
                  "--complication", "three_hand_date"]
        first = dispatch_cli(common)
        second = dispatch_cli(common)
        self.assertFalse(first["idempotent_replay"])
        self.assertTrue(second["idempotent_replay"])
        self.assertEqual(second["ledger_entry"]["entry_id"], first["ledger_entry"]["entry_id"])
        self.assertEqual(second["adjudication"]["adjudication_id"],
                         first["adjudication"]["adjudication_id"])

        fetched = dispatch_cli(["--db-path", db, "adjudication", "--request-id", "REQ-CLI-IDEM"])
        self.assertEqual(fetched["status"], "ADJUDICATION_FOUND")
        self.assertEqual(fetched["adjudication"]["request_id"], "REQ-CLI-IDEM")


class TestConfigConcurrencyPinning(unittest.TestCase):
    """Requirement 5: stale un-recorded combos cannot commit under config drift."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_drifted_commit_is_rejected_with_zero_writes(self) -> None:
        pipe = WatchCalibPipeline(db_path=self.tmp / "drift.sqlite3")
        status = pipe.registry.current_status()
        routed = pipe.router.route_request(
            dict(THREE_HAND_REQUEST, request_id="REQ-DRIFT-COMMIT"),
            layers=pipe.layers_cfg["layers"],
            experiments=pipe.layers_cfg["experiments"],
            config_hash=status.config_hash,
        )
        matrix = pipe.matrix.arbitrate(
            [
                {
                    "exp_id": s.exp_id, "layer_id": s.layer_id, "layer_mode": s.layer_mode,
                    "mutex_domain": s.mutex_domain, "assigned_arm": s.assigned_arm,
                    "bucket_id": s.bucket_id, "priority_rank": s.priority_rank,
                    "layer_weight": s.layer_weight, "status": "ACTIVE",
                }
                for s in routed.active_slots
            ],
            config_hash=status.config_hash,
        )
        sheet = pipe.adjudicator.adjudicate(
            routed=routed, matrix=matrix,
            config_version=status.version, config_hash=status.config_hash,
            raw_payload=THREE_HAND_REQUEST,
        )

        # Concurrent config update lands after the combo was computed but before commit.
        receipt = pipe.registry.transition(
            "exp_turnaround_sla_v1", "PAUSE",
            expected_version=status.version, reason="concurrent config update",
        )
        self.assertEqual(receipt.new_version, status.version + 1)
        new_status = pipe.registry.current_status()

        with self.assertRaises(DispatchConfigConflictError) as ctx:
            pipe.ledger.record_dispatch_adjudication(sheet)
        self.assertEqual(ctx.exception.expected_version, status.version)
        self.assertEqual(ctx.exception.actual_version, new_status.version)
        self.assertIsInstance(ctx.exception, Exception)  # also StaleVersionError subclass

        # Nothing was recorded: no adjudication row and no ledger voucher.
        self.assertIsNone(pipe.store.get_adjudication_by_request_id("REQ-DRIFT-COMMIT"))
        self.assertEqual(pipe.store.get_status().ledger_count, 0)
        self.assertTrue(pipe.ledger.verify_integrity().valid)

    def test_pipeline_recomputes_after_commit_conflict(self) -> None:
        pipe = WatchCalibPipeline(db_path=self.tmp / "retry-commit.sqlite3")
        original_commit = pipe.store.commit_dispatch_adjudication
        calls = {"n": 0}

        def flaky_commit(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise DispatchConfigConflictError(1, 2, "old-hash", "new-hash")
            return original_commit(**kwargs)

        pipe.store.commit_dispatch_adjudication = flaky_commit
        result = pipe.assign_dispatch(dict(THREE_HAND_REQUEST, request_id="REQ-COMMIT-RETRY"))
        self.assertEqual(result["status"], "ASSIGNED")
        self.assertEqual(calls["n"], 2)
        entries = pipe.ledger.list_entries(limit=100)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].request_id, "REQ-COMMIT-RETRY")
        # The committed sheet is pinned to the config state at the successful commit.
        self.assertEqual(result["adjudication"]["config_hash"], entries[0].config_hash)

    def test_real_concurrent_config_updates_never_corrupt_chain(self) -> None:
        db = self.tmp / "concurrent.sqlite3"
        pipe = WatchCalibPipeline(db_path=db)
        pipe.config_commit_max_attempts = 40
        stop = threading.Event()
        errors: list[BaseException] = []

        def config_worker() -> None:
            try:
                for _ in range(25):
                    if stop.is_set():
                        break
                    st = pipe.registry.current_status()
                    try:
                        pipe.registry.transition(
                            "exp_turnaround_sla_v1", "PAUSE",
                            expected_version=st.version, reason="concurrent worker",
                        )
                    except Exception:
                        # Optimistic lock losers retry with the fresh version.
                        pass
            except BaseException as exc:  # pragma: no cover - reported via list
                errors.append(exc)

        worker = threading.Thread(target=config_worker, daemon=True)
        worker.start()
        try:
            result = pipe.assign_dispatch(dict(CHRONO_REQUEST, request_id="REQ-CONCURRENT-1"))
        finally:
            stop.set()
            worker.join(timeout=10)

        self.assertFalse(errors, errors)
        self.assertEqual(result["request_id"], "REQ-CONCURRENT-1")
        row = pipe.ledger.get_adjudication_sheet("REQ-CONCURRENT-1")
        self.assertIsNotNone(row)
        self.assertEqual(row["config_hash"], result["ledger_entry"]["config_hash"])
        self.assertTrue(pipe.ledger.verify_integrity().valid)
        # Retry the same id while config keeps moving: original sheet is returned.
        replay = pipe.assign_dispatch(dict(CHRONO_REQUEST, request_id="REQ-CONCURRENT-1"))
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(
            replay["ledger_entry"]["entry_id"], result["ledger_entry"]["entry_id"]
        )


class TestAdjudicationHttpApi(unittest.TestCase):
    """HTTP surface for the dispatch entry and verdict fetch."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.pipe = WatchCalibPipeline(db_path=self.tmp / "http_adj.sqlite3")
        self.server = WatchCalibHttpServer(("127.0.0.1", 0), self.pipe)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self._tmp.cleanup()

    def _post(self, body: dict, path: str = "/api/v1/route/assign") -> dict:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read().decode("utf-8"))

    def test_assign_retry_and_get_adjudication_endpoint(self) -> None:
        body = dict(CHRONO_REQUEST, request_id="REQ-HTTP-ADJ-1",
                    layer_risks={"layer_sla_penalty_ortho": {"risk_score": 0.96}},
                    cascade_bindings=[])
        first = self._post(body)
        self.assertEqual(first["adjudication"]["decision_status"], "GUARDRAIL_ADJUSTED")
        second = self._post(body)
        self.assertTrue(second["idempotent_replay"])
        self.assertEqual(first["ledger_entry"]["entry_id"], second["ledger_entry"]["entry_id"])

        with urllib.request.urlopen(
            f"http://127.0.0.1:{self.port}/api/v1/dispatch/adjudication?request_id=REQ-HTTP-ADJ-1",
            timeout=5,
        ) as resp:
            self.assertEqual(resp.status, 200)
            doc = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(doc["found"])
        self.assertEqual(doc["adjudication"]["request_id"], "REQ-HTTP-ADJ-1")
        self.assertIsNotNone(doc["response"])

        # The adjudication-vocabulary POST alias runs the same idempotent entry.
        alias = self._post(body, path="/api/v1/dispatch/adjudicate")
        self.assertTrue(alias["idempotent_replay"])

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}/api/v1/dispatch/adjudication?request_id=MISSING",
                timeout=5,
            )
        self.assertEqual(ctx.exception.code, 404)
        ctx.exception.close()

        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/routes", timeout=5) as resp:
            routes = json.loads(resp.read().decode("utf-8"))
        paths = {r["path"] for r in routes["routes"]}
        self.assertIn("/api/v1/dispatch/adjudication", paths)
        self.assertIn("/api/v1/dispatch/adjudicate", paths)

    def test_adjudication_endpoint_requires_request_id(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}/api/v1/dispatch/adjudication", timeout=5
            )
        self.assertEqual(ctx.exception.code, 400)
        ctx.exception.close()


if __name__ == "__main__":
    unittest.main()
