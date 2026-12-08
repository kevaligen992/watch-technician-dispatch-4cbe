"""Out-of-sample OOD sensitivity, permutation invariance, and SRM calibration probe."""

from __future__ import annotations

from typing import Any, Sequence

from watch_calib_ab.caliber_ortho_matrix.contracts import LayerCandidateExp
from watch_calib_ab.caliber_ortho_matrix.service import CaliberOrthoMatrixService
from watch_calib_ab.horology_uplift_eval.service import HorologyUpliftEvalService
from watch_calib_ab.rework_cap_breaker.service import (
    ReworkCapBreakerService,
    helmholtz_free_energy,
)
from watch_calib_ab.timing_srm_monitor.service import TimingSrmMonitorService
from watch_calib_ab.watch_req_router.contracts import DispatchRouteRequest
from watch_calib_ab.watch_req_router.service import pick_arm_for_bucket, salted_sha256_bucket

from .contracts import (
    BucketUniformityProbeResult,
    OosProbeReport,
    OosProbeSampleResult,
    PermutationConsistencyResult,
)


class HorologyOosProbeService:
    """Evaluates OOD request sensitivity, permutation invariance, and SRM calibration."""

    def __init__(
        self,
        srm_monitor: TimingSrmMonitorService,
        breaker_service: ReworkCapBreakerService,
        uplift_eval: HorologyUpliftEvalService,
        matrix_service: CaliberOrthoMatrixService | None = None,
    ) -> None:
        self.srm_monitor = srm_monitor
        self.breaker_service = breaker_service
        self.uplift_eval = uplift_eval
        self.matrix_service = matrix_service or CaliberOrthoMatrixService()

    def probe_permutation_invariance(
        self,
        candidates: Sequence[LayerCandidateExp | dict[str, Any]],
        config_hash: str = "probe",
    ) -> PermutationConsistencyResult:
        """Verify conflict arbitration produces identical primary winners across cyclic rotations."""
        items = list(candidates)
        if not items:
            raise ValueError("candidates cannot be empty for permutation invariance probe")
        rotations = [items[idx:] + items[:idx] for idx in range(len(items))]
        rotations.append(list(reversed(items)))

        winners: list[str | None] = []
        signatures: set[str] = set()
        for perm in rotations:
            mat = self.matrix_service.arbitrate(perm, config_hash=config_hash)
            winners.append(mat.primary_winner.exp_id if mat.primary_winner else None)
            signatures.add(mat.signature)

        consistent = len(set(winners)) == 1 and len(signatures) == 1
        return PermutationConsistencyResult(
            permutation_count=len(rotations),
            consistent=consistent,
            canonical_winner_id=winners[0],
            observed_winner_ids=tuple(winners),
        )

    def probe_bucket_uniformity(
        self,
        layer_salt: str,
        routing_keys: Sequence[str],
        expected_ratios: dict[str, float],
        total_buckets: int = 10000,
    ) -> BucketUniformityProbeResult:
        """Verify SHA-256 salted bucketing matches expected ratios without SRM bias."""
        if not routing_keys:
            raise ValueError("routing_keys cannot be empty")
        counts: dict[str, int] = {str(arm): 0 for arm in expected_ratios}
        for key in routing_keys:
            bucket = salted_sha256_bucket(layer_salt, key, total_buckets=total_buckets)
            arm = pick_arm_for_bucket(bucket, expected_ratios, total_buckets=total_buckets)
            counts[arm] = counts.get(arm, 0) + 1
        srm = self.srm_monitor.evaluate_srm(
            layer_id=f"uniformity_{layer_salt}",
            observed_counts=counts,
            expected_ratios=expected_ratios,
        )
        return BucketUniformityProbeResult(
            layer_salt=layer_salt,
            sample_size=len(routing_keys),
            arm_counts=counts,
            chi2_statistic=srm.chi2_statistic,
            p_value=srm.p_value,
            srm_detected=srm.srm_detected,
        )

    def sweep_temperature_sensitivity(
        self,
        logits: Sequence[float],
        temperatures: Sequence[float],
    ) -> dict[str, float]:
        """Measure Helmholtz free-energy sensitivity across temperature scaling values."""
        return {
            f"T={float(temp):.2f}": helmholtz_free_energy(logits, temperature=float(temp))
            for temp in temperatures
        }

    def run_probe(
        self,
        requests: Sequence[DispatchRouteRequest | dict[str, Any]],
        observed_arm_counts: dict[str, int],
        expected_arm_ratios: dict[str, float],
        eval_cohorts: Sequence[dict[str, Any]] = (),
        config_hash: str = "seed",
    ) -> OosProbeReport:
        """Probe OOD rejection sensitivity alongside SRM calibration and cohort uplift safety."""
        if not requests:
            raise ValueError("At least one probe request is required")

        sample_results: list[OosProbeSampleResult] = []
        in_dist_total = 0
        in_dist_accepted = 0
        ood_count = 0

        for idx, item in enumerate(requests):
            if isinstance(item, DispatchRouteRequest):
                req_id = item.request_id
                cal_code = item.caliber_spec.caliber_code
                logits = item.risk_logits
                rate_err = item.rate_error_sec_day
                rw_days = item.rework_days
                is_grand = item.caliber_spec.complication_tier >= 5
            else:
                req_id = str(item.get("request_id", f"PROBE-{idx}"))
                cal_code = str(item.get("caliber_code") or item.get("caliber_raw") or "UNKNOWN")
                logits = tuple(float(x) for x in item.get("risk_logits", (2.1, 0.0, -1.2)))
                rate_err = float(item.get("rate_error_sec_day", 1.85))
                rw_days = float(item.get("rework_days", 14.2))
                is_grand = bool(item.get("is_ood_expected", False))

            decision = self.breaker_service.evaluate(
                exp_id=f"probe_{cal_code}",
                sample_size=int(item.get("sample_size", 40)) if isinstance(item, dict) else 40,
                rework_count=int(item.get("rework_count", 1)) if isinstance(item, dict) else 1,
                logits=logits,
                rate_error_sec_day=rate_err,
                rework_days=rw_days,
                config_hash=config_hash,
            )
            if decision.ood_rejected:
                ood_count += 1
            if not is_grand and rate_err <= 4.0:
                in_dist_total += 1
                if not decision.ood_rejected:
                    in_dist_accepted += 1

            safe_arm = decision.fallback_arm if decision.tripped else "treatment_eligible"
            sample_results.append(
                OosProbeSampleResult(
                    request_id=req_id,
                    caliber_code=cal_code,
                    free_energy=decision.free_energy,
                    z_norm=decision.z_norm,
                    ood_rejected=decision.ood_rejected,
                    breaker_tripped=decision.tripped,
                    assigned_safe_arm=safe_arm,
                )
            )

        srm_res = self.srm_monitor.evaluate_srm(
            layer_id="oos_probe_srm",
            observed_counts=observed_arm_counts,
            expected_ratios=expected_arm_ratios,
        )

        uplift_summary = self.uplift_eval.evaluate_suite(eval_cohorts)
        valid_eces = [c.ece for c in uplift_summary.cohort_results if c.status_code != "EMPTY_COHORT"]
        mean_ece = (sum(valid_eces) / float(len(valid_eces))) if valid_eces else 0.0

        n_req = len(sample_results)
        ood_rate = float(ood_count) / float(n_req)
        in_dist_acc = (float(in_dist_accepted) / float(in_dist_total)) if in_dist_total > 0 else 1.0
        passed_safety = (not srm_res.srm_detected) and in_dist_acc >= 0.5

        return OosProbeReport(
            probe_count=n_req,
            ood_rejection_count=ood_count,
            ood_rejection_rate=ood_rate,
            in_dist_acceptance_rate=in_dist_acc,
            srm_alert_detected=srm_res.srm_detected,
            srm_chi2_statistic=srm_res.chi2_statistic,
            srm_p_value=srm_res.p_value,
            uplift_status_code=uplift_summary.status_code,
            calibration_ece=mean_ece,
            sample_results=tuple(sample_results),
            passed_safety_checks=passed_safety,
        )
