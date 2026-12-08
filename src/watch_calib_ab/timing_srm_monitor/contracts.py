"""Contracts for SRM chi-square monitoring and Welford 30-day rework telemetry."""

from __future__ import annotations

from dataclasses import dataclass

DEFAULT_WELFORD_EPS = 1e-12
DEFAULT_SRM_ALPHA = 0.01


@dataclass(frozen=True)
class SrmCheckResult:
    """Result of Pearson chi-square Sample Ratio Mismatch test."""

    layer_id: str
    total_samples: int
    degrees_of_freedom: int
    chi2_statistic: float
    p_value: float
    alpha: float
    srm_detected: bool
    status_code: str
    arm_deviations: dict[str, float]


@dataclass(frozen=True)
class WelfordCohortStats:
    """Single-pass Welford summary over rate-error and rework telemetry."""

    cohort_id: str
    count: int
    mean: float
    m2: float
    variance: float
    std_dev: float
    min_value: float
    max_value: float
    rework_count: int
    rework_rate: float
    zero_variance_guarded: bool
    eps: float


@dataclass(frozen=True)
class TelemetryMonitorReport:
    """Combined SRM and Welford telemetry report for a dispatch monitoring batch."""

    srm_results: tuple[SrmCheckResult, ...]
    cohort_stats: tuple[WelfordCohortStats, ...]
    has_srm_alert: bool
    max_chi2: float
