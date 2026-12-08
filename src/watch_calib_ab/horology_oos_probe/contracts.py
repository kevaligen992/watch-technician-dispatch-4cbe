"""Contracts for out-of-sample OOD sensitivity and SRM calibration probing."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class OosProbeSampleResult:
    """Sensitivity and OOD guard result for one out-of-sample watch request."""

    request_id: str
    caliber_code: str
    free_energy: float
    z_norm: float
    ood_rejected: bool
    breaker_tripped: bool
    assigned_safe_arm: str


@dataclass(frozen=True)
class PermutationConsistencyResult:
    """Verifies order invariance of mutex/orthogonal arbitration across input permutations."""

    permutation_count: int
    consistent: bool
    canonical_winner_id: str | None
    observed_winner_ids: tuple[str | None, ...]


@dataclass(frozen=True)
class BucketUniformityProbeResult:
    """Empirical SRM calibration check over synthetic SHA-256 salted routing keys."""

    layer_salt: str
    sample_size: int
    arm_counts: dict[str, int]
    chi2_statistic: float
    p_value: float
    srm_detected: bool


@dataclass(frozen=True)
class OosProbeReport:
    """Comprehensive OOS sensitivity, order invariance, and SRM calibration report."""

    probe_count: int
    ood_rejection_count: int
    ood_rejection_rate: float
    in_dist_acceptance_rate: float
    srm_alert_detected: bool
    srm_chi2_statistic: float
    srm_p_value: float
    uplift_status_code: str
    calibration_ece: float
    sample_results: tuple[OosProbeSampleResult, ...]
    passed_safety_checks: bool
