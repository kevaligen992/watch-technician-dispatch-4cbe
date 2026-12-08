"""Safe treatment vs control horology uplift evaluation with empty/all-negative guards."""

from __future__ import annotations

import math
from typing import Any, Sequence

from watch_calib_ab.rework_cap_breaker.contracts import ReworkGuardrailPolicy
from watch_calib_ab.timing_srm_monitor.contracts import DEFAULT_WELFORD_EPS
from watch_calib_ab.timing_srm_monitor.service import WelfordOnlineTracker

from .contracts import CohortUpliftResult, UpliftEvalSummary, WatchEvalSample


def compute_brier_and_ece(samples: Sequence[WatchEvalSample], bins: int = 10) -> tuple[float, float]:
    """Compute Brier score and Expected Calibration Error safely for empty or uniform cohorts."""
    if not samples:
        return 0.0, 0.0
    n = float(len(samples))
    brier = sum((s.prob - float(s.rework)) ** 2 for s in samples) / n
    bucket_probs: list[list[float]] = [[] for _ in range(bins)]
    bucket_labels: list[list[int]] = [[] for _ in range(bins)]
    for s in samples:
        idx = min(bins - 1, max(0, int(s.prob * bins)))
        bucket_probs[idx].append(s.prob)
        bucket_labels[idx].append(s.rework)
    ece = 0.0
    for probs_bin, labels_bin in zip(bucket_probs, bucket_labels):
        if not probs_bin:
            continue
        conf = sum(probs_bin) / float(len(probs_bin))
        acc = sum(labels_bin) / float(len(labels_bin))
        ece += (float(len(probs_bin)) / n) * abs(acc - conf)
    return brier, ece


class HorologyUpliftEvalService:
    """Evaluates rate-error improvement and 30-day rework guardrails across cohorts."""

    def __init__(self, policy: ReworkGuardrailPolicy | None = None) -> None:
        self.policy = policy or ReworkGuardrailPolicy()

    def evaluate_cohort(
        self,
        cohort_id: str,
        control: Sequence[WatchEvalSample | dict[str, Any]],
        treatment: Sequence[WatchEvalSample | dict[str, Any]],
    ) -> CohortUpliftResult:
        """Compute uplift and guardrail status for a single control/treatment cohort."""
        ctrl_samples = [
            s if isinstance(s, WatchEvalSample) else WatchEvalSample.from_dict(s) for s in control
        ]
        trt_samples = [
            s if isinstance(s, WatchEvalSample) else WatchEvalSample.from_dict(s) for s in treatment
        ]

        if not ctrl_samples or not trt_samples:
            return CohortUpliftResult(
                cohort_id=cohort_id,
                status_code="EMPTY_COHORT",
                control_count=len(ctrl_samples),
                treatment_count=len(trt_samples),
                control_mean_rate_error=0.0,
                treatment_mean_rate_error=0.0,
                rate_error_delta=0.0,
                control_rework_rate=0.0,
                treatment_rework_rate=0.0,
                rework_rate_uplift=0.0,
                welch_z_score=0.0,
                guardrail_passed=False,
                brier_score=0.0,
                ece=0.0,
            )

        ctrl_tracker = WelfordOnlineTracker(cohort_id=f"{cohort_id}:ctrl", eps=DEFAULT_WELFORD_EPS)
        for s in ctrl_samples:
            ctrl_tracker.update(s.rate_error, s.rework)
        ctrl_stats = ctrl_tracker.finalize()

        trt_tracker = WelfordOnlineTracker(cohort_id=f"{cohort_id}:trt", eps=DEFAULT_WELFORD_EPS)
        for s in trt_samples:
            trt_tracker.update(s.rate_error, s.rework)
        trt_stats = trt_tracker.finalize()

        all_samples = ctrl_samples + trt_samples
        all_negative = all(s.rework == 1 for s in all_samples)
        brier, ece = compute_brier_and_ece(trt_samples)

        rate_delta = trt_stats.mean - ctrl_stats.mean
        rework_uplift = trt_stats.rework_rate - ctrl_stats.rework_rate

        se = math.sqrt(
            (ctrl_stats.variance / float(ctrl_stats.count))
            + (trt_stats.variance / float(trt_stats.count))
            + DEFAULT_WELFORD_EPS
        )
        welch_z = rate_delta / se

        guardrail_ok = (
            trt_stats.rework_rate <= self.policy.max_30d_rework_rate
            and rework_uplift <= self.policy.max_relative_uplift
            and not all_negative
        )
        status_code = "ALL_NEGATIVE_BUCKET" if all_negative else (
            "OK" if guardrail_ok else "GUARDRAIL_BREACHED"
        )

        return CohortUpliftResult(
            cohort_id=cohort_id,
            status_code=status_code,
            control_count=ctrl_stats.count,
            treatment_count=trt_stats.count,
            control_mean_rate_error=ctrl_stats.mean,
            treatment_mean_rate_error=trt_stats.mean,
            rate_error_delta=rate_delta,
            control_rework_rate=ctrl_stats.rework_rate,
            treatment_rework_rate=trt_stats.rework_rate,
            rework_rate_uplift=rework_uplift,
            welch_z_score=welch_z,
            guardrail_passed=guardrail_ok,
            brier_score=brier,
            ece=ece,
        )

    def evaluate_suite(self, cohorts: Sequence[dict[str, Any]]) -> UpliftEvalSummary:
        """Evaluate a list of named cohorts and aggregate valid uplift summaries."""
        if not cohorts:
            return UpliftEvalSummary(
                status_code="EMPTY_COHORT",
                cohort_results=(),
                valid_cohort_count=0,
                empty_cohort_count=0,
                all_negative_count=0,
                overall_rate_error_delta=0.0,
                overall_rework_uplift=0.0,
                guardrail_breach_cohorts=(),
            )

        results: list[CohortUpliftResult] = []
        for item in cohorts:
            results.append(
                self.evaluate_cohort(
                    cohort_id=str(item.get("cohort_id", "unnamed_cohort")),
                    control=item.get("control", ()),
                    treatment=item.get("treatment", ()),
                )
            )

        empty_cnt = sum(1 for r in results if r.status_code == "EMPTY_COHORT")
        all_neg_cnt = sum(1 for r in results if r.status_code == "ALL_NEGATIVE_BUCKET")
        valid = [r for r in results if r.status_code not in {"EMPTY_COHORT"}]
        breaches = tuple(r.cohort_id for r in results if not r.guardrail_passed and r.status_code != "EMPTY_COHORT")

        if valid:
            mean_delta = sum(r.rate_error_delta for r in valid) / float(len(valid))
            mean_uplift = sum(r.rework_rate_uplift for r in valid) / float(len(valid))
        else:
            mean_delta = 0.0
            mean_uplift = 0.0

        overall_status = "OK" if valid and not breaches else (
            "EMPTY_COHORT" if not valid else "GUARDRAIL_BREACHED"
        )
        return UpliftEvalSummary(
            status_code=overall_status,
            cohort_results=tuple(results),
            valid_cohort_count=len(valid),
            empty_cohort_count=empty_cnt,
            all_negative_count=all_neg_cnt,
            overall_rate_error_delta=mean_delta,
            overall_rework_uplift=mean_uplift,
            guardrail_breach_cohorts=breaches,
        )
