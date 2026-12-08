"""SRM chi-square monitor and single-pass Welford online telemetry accumulator."""

from __future__ import annotations

import math
from typing import Any, Sequence

from .contracts import (
    DEFAULT_SRM_ALPHA,
    DEFAULT_WELFORD_EPS,
    SrmCheckResult,
    TelemetryMonitorReport,
    WelfordCohortStats,
)


def _chi2_upper_tail_pvalue(chi2_val: float, df: int) -> float:
    """Approximate upper-tail p-value P(X >= chi2_val) for chi-square(df) using pure stdlib math."""
    if df <= 0 or chi2_val <= 0.0:
        return 1.0
    if df == 1:
        return math.erfc(math.sqrt(chi2_val / 2.0))
    if df == 2:
        return math.exp(-chi2_val / 2.0)
    # Wilson-Hilferty normal approximation to chi-square cube-root
    k = float(df)
    ratio = chi2_val / k
    mean_wh = 1.0 - 2.0 / (9.0 * k)
    std_wh = math.sqrt(2.0 / (9.0 * k))
    z = (math.pow(ratio, 1.0 / 3.0) - mean_wh) / std_wh
    return 0.5 * math.erfc(z / math.sqrt(2.0))


class WelfordOnlineTracker:
    """Numerically stable single-pass Welford tracker resilient to 1e5 offsets and constant cohorts."""

    def __init__(self, cohort_id: str, eps: float = DEFAULT_WELFORD_EPS) -> None:
        self.cohort_id = cohort_id
        self.eps = max(1e-18, float(eps))
        self.count = 0
        self.mean = 0.0
        self.m2 = 0.0
        self.min_value = math.inf
        self.max_value = -math.inf
        self.rework_count = 0

    def update(self, value: float, rework_flag: int = 0) -> None:
        val = float(value)
        if not math.isfinite(val):
            raise ValueError(f"Non-finite telemetry value in cohort '{self.cohort_id}': {value}")
        self.count += 1
        delta = val - self.mean
        self.mean += delta / float(self.count)
        delta2 = val - self.mean
        self.m2 = max(0.0, self.m2 + delta * delta2)
        if val < self.min_value:
            self.min_value = val
        if val > self.max_value:
            self.max_value = val
        if int(rework_flag) > 0:
            self.rework_count += 1

    def extend(self, values: Sequence[float], rework_flags: Sequence[int] | None = None) -> None:
        if rework_flags is not None and len(rework_flags) != len(values):
            raise ValueError("rework_flags length must match values length")
        for idx, val in enumerate(values):
            flag = int(rework_flags[idx]) if rework_flags is not None else 0
            self.update(val, flag)

    def normalize(self, value: float) -> float:
        """Z-score using sqrt(variance + eps) with eps strictly inside the radical."""
        if self.count == 0:
            return 0.0
        variance = max(0.0, self.m2 / float(self.count))
        denom = math.sqrt(variance + self.eps)
        return (float(value) - self.mean) / denom

    def finalize(self) -> WelfordCohortStats:
        if self.count == 0:
            return WelfordCohortStats(
                cohort_id=self.cohort_id,
                count=0,
                mean=0.0,
                m2=0.0,
                variance=0.0,
                std_dev=math.sqrt(self.eps),
                min_value=0.0,
                max_value=0.0,
                rework_count=0,
                rework_rate=0.0,
                zero_variance_guarded=True,
                eps=self.eps,
            )
        variance = max(0.0, self.m2 / float(self.count))
        std_dev = math.sqrt(variance + self.eps)
        zero_guarded = variance <= self.eps
        return WelfordCohortStats(
            cohort_id=self.cohort_id,
            count=self.count,
            mean=self.mean,
            m2=self.m2,
            variance=variance,
            std_dev=std_dev,
            min_value=self.min_value,
            max_value=self.max_value,
            rework_count=self.rework_count,
            rework_rate=float(self.rework_count) / float(self.count),
            zero_variance_guarded=zero_guarded,
            eps=self.eps,
        )


class TimingSrmMonitorService:
    """Monitors A/B traffic ratio mismatches (SRM) and 30-day timing rate-error telemetry."""

    def __init__(self, alpha: float = DEFAULT_SRM_ALPHA, eps: float = DEFAULT_WELFORD_EPS) -> None:
        if not (0.0 < alpha < 1.0):
            raise ValueError("alpha must be inside (0, 1)")
        self.alpha = float(alpha)
        self.eps = float(eps)

    def evaluate_srm(
        self,
        layer_id: str,
        observed_counts: dict[str, int],
        expected_ratios: dict[str, float],
        alpha: float | None = None,
    ) -> SrmCheckResult:
        """Compute Pearson chi-square test against expected traffic allocation ratios."""
        if not observed_counts or not expected_ratios:
            raise ValueError("observed_counts and expected_ratios cannot be empty")
        arms = sorted(expected_ratios)
        total_ratio = sum(max(0.0, float(expected_ratios[a])) for a in arms)
        if total_ratio <= 0.0:
            raise ValueError("Sum of expected_ratios must be positive")

        total_samples = sum(int(observed_counts.get(a, 0)) for a in arms)
        for arm, cnt in observed_counts.items():
            if int(cnt) < 0:
                raise ValueError(f"Negative sample count for arm '{arm}'")
            if arm not in expected_ratios:
                raise ValueError(f"Observed arm '{arm}' missing from expected_ratios")

        effective_alpha = self.alpha if alpha is None else float(alpha)
        if total_samples == 0 or len(arms) < 2:
            return SrmCheckResult(
                layer_id=layer_id,
                total_samples=total_samples,
                degrees_of_freedom=max(0, len(arms) - 1),
                chi2_statistic=0.0,
                p_value=1.0,
                alpha=effective_alpha,
                srm_detected=False,
                status_code="INSUFFICIENT_OR_SINGLE_ARM",
                arm_deviations={a: 0.0 for a in arms},
            )

        chi2_stat = 0.0
        deviations: dict[str, float] = {}
        for arm in arms:
            expected_prob = float(expected_ratios[arm]) / total_ratio
            if expected_prob <= 0.0:
                raise ValueError(f"Expected ratio for arm '{arm}' must be strictly positive")
            expected_cnt = float(total_samples) * expected_prob
            observed_cnt = float(observed_counts.get(arm, 0))
            chi2_stat += ((observed_cnt - expected_cnt) ** 2) / expected_cnt
            deviations[arm] = (observed_cnt / float(total_samples)) - expected_prob

        df = len(arms) - 1
        p_val = _chi2_upper_tail_pvalue(chi2_stat, df)
        srm_detected = p_val < effective_alpha
        return SrmCheckResult(
            layer_id=layer_id,
            total_samples=total_samples,
            degrees_of_freedom=df,
            chi2_statistic=chi2_stat,
            p_value=p_val,
            alpha=effective_alpha,
            srm_detected=srm_detected,
            status_code="SRM_ALERT" if srm_detected else "OK",
            arm_deviations=deviations,
        )

    def summarize_cohort(
        self,
        cohort_id: str,
        rate_errors_sec_day: Sequence[float],
        rework_flags: Sequence[int] | None = None,
    ) -> WelfordCohortStats:
        """Run single-pass Welford reduction on a cohort of rate errors and rework indicators."""
        tracker = WelfordOnlineTracker(cohort_id=cohort_id, eps=self.eps)
        tracker.extend(rate_errors_sec_day, rework_flags)
        return tracker.finalize()

    def analyze_batch(
        self,
        srm_batches: Sequence[dict[str, Any]],
        welford_cohorts: Sequence[dict[str, Any]],
    ) -> TelemetryMonitorReport:
        """Evaluate multiple SRM layer checks and Welford telemetry cohorts in one pass."""
        srm_results: list[SrmCheckResult] = []
        for batch in srm_batches:
            srm_results.append(
                self.evaluate_srm(
                    layer_id=str(batch["layer_id"]),
                    observed_counts={str(k): int(v) for k, v in dict(batch["observed_counts"]).items()},
                    expected_ratios={str(k): float(v) for k, v in dict(batch["expected_ratios"]).items()},
                )
            )
        cohorts: list[WelfordCohortStats] = []
        for cohort in welford_cohorts:
            cohorts.append(
                self.summarize_cohort(
                    cohort_id=str(cohort["cohort_id"]),
                    rate_errors_sec_day=[float(x) for x in cohort.get("rate_errors_sec_day", ())],
                    rework_flags=[int(x) for x in cohort["rework_flags"]]
                    if "rework_flags" in cohort
                    else None,
                )
            )
        has_alert = any(item.srm_detected for item in srm_results)
        max_chi2 = max((item.chi2_statistic for item in srm_results), default=0.0)
        return TelemetryMonitorReport(
            srm_results=tuple(srm_results),
            cohort_stats=tuple(cohorts),
            has_srm_alert=has_alert,
            max_chi2=max_chi2,
        )
