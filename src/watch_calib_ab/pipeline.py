"""End-to-end orchestration pipeline connecting all eight horology A/B subpackages."""

from __future__ import annotations

from dataclasses import asdict
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Sequence

from watch_calib_ab.caliber_ab_ledger import CaliberAbLedgerService
from watch_calib_ab.caliber_ortho_matrix import CaliberOrthoMatrixService, slots_to_candidates
from watch_calib_ab.exp_wal_store import HorologyExpWalStore
from watch_calib_ab.horology_oos_probe import HorologyOosProbeService
from watch_calib_ab.horology_uplift_eval import HorologyUpliftEvalService
from watch_calib_ab.rework_cap_breaker import ReworkCapBreakerService, ReworkGuardrailPolicy
from watch_calib_ab.timing_srm_monitor import TimingSrmMonitorService
from watch_calib_ab.watch_exp_registry import WatchExpRegistryService
from watch_calib_ab.watch_req_router import WatchReqRouterService


def find_project_root() -> Path:
    """Resolve repository root containing configs/ and sample_data/."""
    env_root = os.environ.get("WATCH_CALIB_PROJECT_ROOT")
    if env_root:
        return Path(env_root).resolve()
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "configs" / "watch_exp_policy.json").is_file():
            return parent
    return Path.cwd()


class WatchCalibPipeline:
    """Facade orchestrating routing, arbitration, SRM/Welford, breaker, registry, ledger, and OOS probe."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        policy_path: str | Path | None = None,
        layers_path: str | Path | None = None,
    ) -> None:
        self.project_root = find_project_root()
        resolved_policy = Path(
            policy_path
            or os.environ.get("WATCH_CALIB_POLICY_PATH")
            or self.project_root / "configs" / "watch_exp_policy.json"
        )
        resolved_layers = Path(
            layers_path
            or os.environ.get("WATCH_CALIB_LAYERS_PATH")
            or self.project_root / "configs" / "caliber_layers_seed.json"
        )
        self.policy_cfg = json.loads(resolved_policy.read_text(encoding="utf-8"))
        self.layers_cfg = json.loads(resolved_layers.read_text(encoding="utf-8"))

        default_db = os.environ.get(
            "WATCH_CALIB_DB_PATH",
            str(Path(tempfile.gettempdir()) / "watch_calib_ab.sqlite3"),
        )
        self.store = HorologyExpWalStore(
            db_path=db_path or default_db,
            salt_seed=str(self.policy_cfg.get("salt_seed", "horology-dispatch-2026-v1")),
        )

        guard_raw = dict(self.policy_cfg.get("rework_guardrail", {}))
        cal_raw = dict(self.policy_cfg.get("calibration", {}))
        base_raw = dict(self.policy_cfg.get("baseline_stats", {}))
        self.guardrail_policy = ReworkGuardrailPolicy(
            max_30d_rework_rate=float(guard_raw.get("max_30d_rework_rate", 0.065)),
            max_relative_uplift=float(guard_raw.get("max_relative_uplift", 0.02)),
            min_sample_size=int(guard_raw.get("min_sample_size", 30)),
            baseline_rate=float(guard_raw.get("baseline_rate", 0.032)),
            temperature=float(cal_raw.get("temperature", 1.35)),
            free_energy_threshold=float(cal_raw.get("free_energy_threshold", -1.8)),
            z_norm_threshold=float(cal_raw.get("z_norm_threshold", 4.2)),
            mean_rate_error=float(base_raw.get("mean_rate_error", 1.85)),
            std_rate_error=float(base_raw.get("std_rate_error", 1.15)),
            mean_rework_days=float(base_raw.get("mean_rework_days", 14.2)),
            std_rework_days=float(base_raw.get("std_rework_days", 4.5)),
        )

        self.router = WatchReqRouterService()
        self.matrix = CaliberOrthoMatrixService()
        self.srm_monitor = TimingSrmMonitorService(
            alpha=float(self.policy_cfg.get("srm_alpha", 0.01)),
            eps=float(cal_raw.get("welford_eps", 1e-12)),
        )
        self.breaker = ReworkCapBreakerService(policy=self.guardrail_policy)
        self.uplift_eval = HorologyUpliftEvalService(policy=self.guardrail_policy)
        self.ledger = CaliberAbLedgerService(store=self.store)
        self.registry = WatchExpRegistryService(
            store=self.store,
            matrix_service=self.matrix,
            breaker_service=self.breaker,
            ledger_service=self.ledger,
        )
        self.oos_probe = HorologyOosProbeService(
            srm_monitor=self.srm_monitor,
            breaker_service=self.breaker,
            uplift_eval=self.uplift_eval,
            matrix_service=self.matrix,
        )
        self.registry.bootstrap_seed(self.layers_cfg.get("experiments", ()))

    def assign_dispatch(
        self,
        raw_request: dict[str, Any],
        extra_experiments: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Execute request cleaning, orthogonal/mutex routing, OOD guard, and ledger recording."""
        status = self.registry.current_status()
        overrides = self.registry.status_overrides()
        experiments = list(extra_experiments) if extra_experiments is not None else list(
            self.layers_cfg.get("experiments", ())
        )
        routed = self.router.route_request(
            raw_payload=raw_request,
            layers=self.layers_cfg.get("layers", ()),
            experiments=experiments,
            config_hash=status.config_hash,
            status_overrides=overrides,
        )

        if routed.active_slots:
            candidates = slots_to_candidates(routed.active_slots, status_overrides=overrides)
            matrix_res = self.matrix.arbitrate(candidates, config_hash=status.config_hash)
            winner_id = matrix_res.primary_winner.exp_id if matrix_res.primary_winner else "control_baseline"
        else:
            fallback_cand = [
                {
                    "exp_id": "control_baseline",
                    "layer_id": "baseline_fallback",
                    "layer_mode": "orthogonal",
                    "mutex_domain": "baseline",
                    "assigned_arm": "control_baseline",
                    "bucket_id": 0,
                    "priority_rank": 999,
                    "layer_weight": 0,
                    "status": "ACTIVE",
                }
            ]
            matrix_res = self.matrix.arbitrate(fallback_cand, config_hash=status.config_hash)
            winner_id = "control_baseline"

        breaker_res = self.breaker.evaluate(
            exp_id=winner_id,
            sample_size=int(raw_request.get("sample_size", 45)),
            rework_count=int(raw_request.get("rework_count", 1)),
            logits=routed.request.risk_logits,
            baseline_rate=self.guardrail_policy.baseline_rate,
            rate_error_sec_day=routed.request.rate_error_sec_day,
            rework_days=routed.request.rework_days,
            config_hash=status.config_hash,
            matrix=matrix_res,
        )
        ledger_rec = self.ledger.record_assignment(routed, matrix_res, breaker=breaker_res)

        final_arm = (
            breaker_res.fallback_arm
            if breaker_res.tripped or not matrix_res.primary_winner
            else matrix_res.primary_winner.assigned_arm
        )
        return {
            "status": "OOD_FALLBACK" if breaker_res.ood_rejected else (
                "BREAKER_FALLBACK" if breaker_res.tripped else "ASSIGNED"
            ),
            "config_hash": status.config_hash,
            "degraded_mode": status.degraded_mode,
            "request": asdict(routed.request),
            "final_arm": final_arm,
            "winner_exp_id": winner_id,
            "matrix": {
                "selected_experiments": [asdict(s) for s in matrix_res.selected_experiments],
                "suppressed_conflicts": [asdict(c) for c in matrix_res.suppressed_conflicts],
                "cache_hit": matrix_res.cache_hit,
            },
            "skipped_windows": list(routed.skipped_windows),
            "overlap_warnings": [asdict(w) for w in routed.overlap_warnings],
            "breaker": asdict(breaker_res),
            "ledger_entry": asdict(ledger_rec),
        }

    def evaluate_breaker_and_trip(
        self,
        exp_id: str,
        sample_size: int,
        rework_count: int,
        logits: Sequence[float] = (2.1, 0.0, -1.2),
        baseline_rate: float | None = None,
        rate_error_sec_day: float | None = None,
        rework_days: float | None = None,
    ) -> dict[str, Any]:
        """Evaluate 30-day rework telemetry and trip experiment back to control on breach."""
        status = self.registry.current_status()
        decision = self.breaker.evaluate(
            exp_id=exp_id,
            sample_size=sample_size,
            rework_count=rework_count,
            logits=logits,
            baseline_rate=baseline_rate,
            rate_error_sec_day=rate_error_sec_day,
            rework_days=rework_days,
            config_hash=status.config_hash,
        )
        self.store.record_telemetry_snapshot(
            snapshot_id=f"snap_{exp_id}_{status.version}",
            exp_id=exp_id,
            sample_size=decision.sample_size,
            rework_rate=decision.rework_rate,
            mean_rate_error=rate_error_sec_day if rate_error_sec_day is not None else self.guardrail_policy.mean_rate_error,
            status=decision.action,
        )
        receipts = self.registry.apply_breaker_trips([decision])
        if not receipts:
            self.ledger.record_breaker_trip(decision, request_id="CLI_OR_API_BREAKER")

        updated_status = self.registry.current_status()
        return {
            "decision": asdict(decision),
            "transition_receipts": [asdict(r) for r in receipts],
            "config_hash": updated_status.config_hash,
            "version": updated_status.version,
            "cache_alignment": asdict(self.registry.verify_cache_alignment()),
        }

    def run_demo(self, export_path: str | Path | None = None) -> dict[str, Any]:
        """Execute normal end-to-end sample workflow using bundled sample_data."""
        req_doc = json.loads(
            (self.project_root / "sample_data" / "dirty_dispatch_requests.json").read_text(encoding="utf-8")
        )
        tel_doc = json.loads(
            (self.project_root / "sample_data" / "rework_telemetry_batch.json").read_text(encoding="utf-8")
        )
        eval_doc = json.loads(
            (self.project_root / "sample_data" / "horology_eval_scenarios.json").read_text(encoding="utf-8")
        )

        assignments = [self.assign_dispatch(req) for req in req_doc["requests"][:2]]
        monitor_report = self.srm_monitor.analyze_batch(
            srm_batches=tel_doc["srm_batches"][:1],
            welford_cohorts=tel_doc["welford_cohorts"][:2],
        )
        uplift_summary = self.uplift_eval.evaluate_suite(eval_doc["cohorts"])
        oos_report = self.oos_probe.run_probe(
            requests=req_doc["requests"],
            observed_arm_counts=tel_doc["srm_batches"][0]["observed_counts"],
            expected_arm_ratios=tel_doc["srm_batches"][0]["expected_ratios"],
            eval_cohorts=eval_doc["cohorts"],
            config_hash=self.registry.current_status().config_hash,
        )

        target_export = Path(
            export_path
            or os.environ.get("WATCH_CALIB_EXPORT_PATH")
            or Path(tempfile.gettempdir()) / "watch_calib_demo_ledger.json"
        )
        export_receipt = self.ledger.export_atomic_json(target_export)

        return {
            "status": "DEMO_OK",
            "store": asdict(self.registry.current_status()),
            "assignments": assignments,
            "srm_and_welford": asdict(monitor_report),
            "uplift_eval": asdict(uplift_summary),
            "oos_probe": asdict(oos_report),
            "ledger_export": asdict(export_receipt),
            "cache_alignment": asdict(self.registry.verify_cache_alignment()),
        }

    def run_degraded(self, export_path: str | Path | None = None) -> dict[str, Any]:
        """Execute degraded-mode scenario: dirty inputs, overlap warnings, OOD spike, and breaker trip."""
        req_doc = json.loads(
            (self.project_root / "sample_data" / "dirty_dispatch_requests.json").read_text(encoding="utf-8")
        )
        tel_doc = json.loads(
            (self.project_root / "sample_data" / "rework_telemetry_batch.json").read_text(encoding="utf-8")
        )

        assignments = [self.assign_dispatch(req) for req in req_doc["requests"]]
        monitor_report = self.srm_monitor.analyze_batch(
            srm_batches=tel_doc["srm_batches"],
            welford_cohorts=tel_doc["welford_cohorts"],
        )
        breaker_outcomes = [
            self.evaluate_breaker_and_trip(
                exp_id=str(evt["exp_id"]),
                sample_size=int(evt["sample_size"]),
                rework_count=int(evt["rework_count"]),
                logits=evt["logits"],
                baseline_rate=float(evt["baseline_rate"]),
                rate_error_sec_day=float(evt["rate_error_sec_day"]),
                rework_days=float(evt["rework_days"]),
            )
            for evt in tel_doc["breaker_events"]
        ]
        target_export = Path(
            export_path
            or Path(tempfile.gettempdir()) / "watch_calib_degraded_ledger.json"
        )
        export_receipt = self.ledger.export_atomic_json(target_export)

        return {
            "status": "DEGRADED_HANDLED",
            "store": asdict(self.registry.current_status()),
            "assignments": assignments,
            "srm_and_welford": asdict(monitor_report),
            "breaker_outcomes": breaker_outcomes,
            "inventory": asdict(self.registry.summarize_inventory()),
            "ledger_export": asdict(export_receipt),
        }
