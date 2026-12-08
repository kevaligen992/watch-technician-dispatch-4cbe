"""End-to-end orchestration pipeline connecting all eight horology A/B subpackages."""

from __future__ import annotations

from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Sequence

from watch_calib_ab.caliber_ab_ledger import CaliberAbLedgerService
from watch_calib_ab.caliber_ortho_matrix import CaliberOrthoMatrixService, slots_to_candidates
from watch_calib_ab.dispatch_adjudicator import (
    DispatchAdjudicationPolicy,
    DispatchAdjudicatorService,
    adjudication_to_dict,
)
from watch_calib_ab.exp_wal_store import DispatchConfigConflictError, HorologyExpWalStore
from watch_calib_ab.horology_oos_probe import HorologyOosProbeService
from watch_calib_ab.horology_uplift_eval import HorologyUpliftEvalService
from watch_calib_ab.rework_cap_breaker import ReworkCapBreakerService, ReworkGuardrailPolicy
from watch_calib_ab.timing_srm_monitor import TimingSrmMonitorService
from watch_calib_ab.watch_exp_registry import WatchExpRegistryService
from watch_calib_ab.watch_req_router import WatchReqRouterService
from watch_calib_ab.watch_req_router.contracts import normalize_horology_text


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
        self.adjudication_policy = DispatchAdjudicationPolicy.from_config(
            self.policy_cfg, guard_raw, cal_raw, base_raw
        )
        self.adjudicator = DispatchAdjudicatorService(
            policy=self.adjudication_policy,
            guardrail_policy=self.guardrail_policy,
        )
        self.config_commit_max_attempts = int(
            self.policy_cfg.get("dispatch_adjudication", {}).get("max_commit_attempts", 6)
        )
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
        """Execute one dispatch entry and return the actually adopted combo.

        Guarantees implemented here:

        * the response carries the final adopted recommendation combination and
          a full verdict sheet (per-layer destination + basis + final result);
        * the sheet is persisted as one hash-chained adjudication voucher;
        * retrying the same normalized ``request_id`` replays the original
          sheet without appending a new ledger record;
        * if config changes between computation and the atomic commit, the
          pinned old combo is rejected and the dispatch is recomputed against
          the newest config before anything is recorded.
        """
        return self._assign_with_config_retry(raw_request, extra_experiments, attempt=0)

    # Semantic aliases for callers using the adjudication / retry vocabulary.
    def adjudicate_dispatch(
        self,
        raw_request: dict[str, Any],
        extra_experiments: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        return self.assign_dispatch(raw_request, extra_experiments)

    def adjudicate(
        self,
        raw_request: dict[str, Any],
        extra_experiments: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Short alias for :meth:`assign_dispatch` returning the verdict sheet."""
        return self.assign_dispatch(raw_request, extra_experiments)

    def adjudicate_request(
        self,
        raw_request: dict[str, Any],
        extra_experiments: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        return self.assign_dispatch(raw_request, extra_experiments)

    def dispatch(
        self,
        raw_request: dict[str, Any],
        extra_experiments: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Entry-point alias matching the "派单入口" vocabulary."""
        return self.assign_dispatch(raw_request, extra_experiments)

    def retry_dispatch(
        self,
        raw_request: dict[str, Any],
        extra_experiments: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        return self.assign_dispatch(raw_request, extra_experiments)

    def get_adjudication(self, request_id: str) -> dict[str, Any] | None:
        """Fetch the original verdict sheet for a dispatch request id."""
        row = self.ledger.get_adjudication_sheet(str(request_id))
        if row is None:
            return None
        return {
            "request_id": row.get("request_id"),
            "adjudication": row.get("sheet"),
            "response": row.get("response"),
            "adjudication_id": row.get("adjudication_id"),
            "config_version": row.get("config_version"),
            "config_hash": row.get("config_hash"),
            "decision_status": row.get("decision_status"),
            "ledger_seq": row.get("ledger_seq"),
            "ledger_entry_id": row.get("ledger_entry_id"),
            "entry_hash": row.get("entry_hash"),
            "created_at_utc": row.get("created_at_utc"),
        }

    @staticmethod
    def _normalized_request_id(raw_request: dict[str, Any]) -> str:
        try:
            return normalize_horology_text(str(raw_request.get("request_id", "")))
        except Exception:
            return ""

    def _replay_stored_assignment(self, row: dict[str, Any]) -> dict[str, Any]:
        """Rebuild the assign response from a stored adjudication row (retry)."""
        stored_response = row.get("response")
        sheet = row.get("sheet") if isinstance(row.get("sheet"), dict) else {}
        if isinstance(stored_response, dict) and stored_response.get("adjudication"):
            response = dict(stored_response)
            response["idempotent_replay"] = True
            adj = dict(response.get("adjudication") or {})
            adj["idempotent_replay"] = True
            response["adjudication"] = adj
            for alias in (
                "adjudication_sheet",
                "verdict_sheet",
                "dispatch_verdict",
                "verdict",
                "decision_sheet",
                "adjudication_record",
            ):
                if alias in response:
                    response[alias] = adj
            return response

        # Fallback: reconstruct from the authoritative sheet + ledger voucher.
        ledger_record = None
        if row.get("ledger_entry_id"):
            ledger_row = self.store.get_ledger_entry(str(row["ledger_entry_id"]))
            if ledger_row is not None:
                from watch_calib_ab.caliber_ab_ledger.contracts import LedgerRecord

                ledger_record = self.ledger._to_record(ledger_row)  # noqa: SLF001
        adj = dict(sheet)
        adj["idempotent_replay"] = True
        adopted = adj.get("adopted_combo", [])
        final = adj.get("final_dispatch", {})
        return {
            "status": "OOD_FALLBACK"
            if adj.get("decision_status") == "ALL_BASELINE"
            else ("BREAKER_FALLBACK" if adj.get("decision_status") != "ADOPTED" else "ASSIGNED"),
            "adjudication_status": adj.get("decision_status"),
            "config_hash": adj.get("config_hash"),
            "config_version": adj.get("config_version"),
            "degraded_mode": bool(row.get("degraded_store")),
            "request_id": adj.get("request_id"),
            "winner_exp_id": final.get("primary_exp_id"),
            "adopted_winner_exp_id": final.get("primary_exp_id"),
            "final_arm": final.get("primary_arm", "control_baseline"),
            "final_dispatch": final,
            "recommended_combo": adopted,
            "adopted_combo": adopted,
            "final_combo": [
                {
                    "layer_id": item.get("layer_id"),
                    "exp_id": item.get("adopted_exp_id"),
                    "arm": item.get("adopted_arm"),
                }
                for item in adopted
            ],
            "combo": adopted,
            "combination": adopted,
            "adjudication": adj,
            "adjudication_sheet": adj,
            "verdict_sheet": adj,
            "dispatch_verdict": adj,
            "layer_decisions": adj.get("layers", []),
            "cascade_plan": adj.get("cascade_plan", {}),
            "attestations": adj.get("attestations", []),
            "ledger_entry": asdict(ledger_record) if ledger_record is not None else None,
            "idempotent_replay": True,
        }

    def _assign_with_config_retry(
        self,
        raw_request: dict[str, Any],
        extra_experiments: Sequence[dict[str, Any]] | None,
        attempt: int,
    ) -> dict[str, Any]:
        request_id_norm = self._normalized_request_id(raw_request)
        if request_id_norm:
            existing = self.ledger.get_adjudication_sheet(request_id_norm)
            if existing is not None:
                # Same dispatch retry: return the original verdict, no new record.
                return self._replay_stored_assignment(existing)

        status = self.registry.current_status()
        try:
            return self._compute_commit_and_respond(raw_request, extra_experiments, status)
        except DispatchConfigConflictError:
            if attempt + 1 >= self.config_commit_max_attempts:
                raise
            # Concurrent config update landed before commit: discard the stale
            # combo and recompute under the newest config; nothing old was written.
            return self._assign_with_config_retry(raw_request, extra_experiments, attempt + 1)

    def _compute_commit_and_respond(
        self,
        raw_request: dict[str, Any],
        extra_experiments: Sequence[dict[str, Any]] | None,
        status: Any,
    ) -> dict[str, Any]:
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

        # Legacy single-primary breaker/OOD evaluation retained for the
        # ``breaker`` response section and cache-compatible telemetry path.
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

        adjudication = self.adjudicator.adjudicate(
            routed=routed,
            matrix=matrix_res,
            config_version=status.version,
            config_hash=status.config_hash,
            raw_payload=raw_request,
            degraded_store=bool(status.degraded_mode),
        )
        ledger_rec, commit_meta = self.ledger.record_dispatch_adjudication(adjudication)

        if commit_meta.get("replayed"):
            # A concurrent identical request won the idempotency race; replay its sheet.
            existing_row = self.ledger.get_adjudication_sheet(routed.request.request_id)
            if existing_row is not None:
                return self._replay_stored_assignment(existing_row)

        adjudication = replace(
            adjudication,
            ledger_seq=ledger_rec.seq,
            ledger_entry_id=ledger_rec.entry_id,
            entry_hash=ledger_rec.entry_hash,
        )
        adj_dict = adjudication_to_dict(adjudication)
        adopted_combo = list(adj_dict["adopted_combo"])
        final = adjudication.final_dispatch

        if breaker_res.ood_rejected or any(
            a["verdict"] == "FAIL" and a["kind"] == "JOINT_COMBO_OOD_GATE"
            for a in adj_dict["attestations"]
        ):
            status_code = "OOD_FALLBACK"
        elif final["rolled_back_layer_count"] > 0 or breaker_res.tripped:
            status_code = "BREAKER_FALLBACK"
        else:
            status_code = "ASSIGNED"

        response: dict[str, Any] = {
            "status": status_code,
            "adjudication_status": adjudication.decision_status,
            "config_hash": adjudication.config_hash,
            "config_version": adjudication.config_version,
            "degraded_mode": status.degraded_mode,
            "request": asdict(routed.request),
            "request_id": adjudication.request_id,
            # Original arbitration winner (pre-guardrail) and the actually adopted one.
            "winner_exp_id": winner_id,
            "adopted_winner_exp_id": final["primary_exp_id"],
            "final_arm": final["primary_arm"],
            "final_dispatch": dict(final),
            # Requirement 1: the entry returns the actually adopted combination.
            "recommended_combo": adopted_combo,
            "adopted_combo": adopted_combo,
            "final_combo": [
                {
                    "layer_id": item["layer_id"],
                    "exp_id": item["adopted_exp_id"],
                    "arm": item["adopted_arm"],
                }
                for item in adopted_combo
            ],
            "combo": adopted_combo,
            "combination": adopted_combo,
            # Requirement 2: the verdict sheet with every layer's destination/basis.
            "adjudication": adj_dict,
            "adjudication_sheet": adj_dict,
            "verdict_sheet": adj_dict,
            "dispatch_verdict": adj_dict,
            "verdict": adj_dict,
            "decision_sheet": adj_dict,
            "adjudication_record": adj_dict,
            "layer_decisions": adj_dict["layers"],
            "cascade_plan": adj_dict["cascade_plan"],
            "attestations": adj_dict["attestations"],
            # Documented legacy contract aliases (SPEC section 1).
            "winner": asdict(matrix_res.primary_winner) if matrix_res.primary_winner else {
                "exp_id": "control_baseline",
                "layer_id": "baseline_fallback",
                "assigned_arm": "control_baseline",
            },
            "layer_slots": [asdict(slot) for slot in routed.active_slots],
            "matrix": {
                "selected_experiments": [asdict(s) for s in matrix_res.selected_experiments],
                "suppressed_conflicts": [asdict(c) for c in matrix_res.suppressed_conflicts],
                "cache_hit": matrix_res.cache_hit,
            },
            "skipped_windows": list(routed.skipped_windows),
            "overlap_warnings": [asdict(w) for w in routed.overlap_warnings],
            "breaker": asdict(breaker_res),
            "ledger_entry": asdict(ledger_rec),
            "idempotent_replay": False,
        }
        # Cache the exact response so a later retry returns the original document.
        self.ledger.save_adjudication_response(adjudication.adjudication_id, response)
        return response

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
