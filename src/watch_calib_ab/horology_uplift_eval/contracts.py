"""Contracts for treatment vs control horology uplift and guardrail evaluation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class WatchEvalSample:
    """Single post-service evaluation record for a watch repair cohort."""

    rate_error: float
    rework: int
    prob: float

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "WatchEvalSample":
        rate_err = float(raw["rate_error"])
        rework = 1 if int(raw.get("rework", 0)) > 0 else 0
        prob = min(1.0, max(0.0, float(raw.get("prob", 0.5))))
        return cls(rate_error=rate_err, rework=rework, prob=prob)


@dataclass(frozen=True)
class CohortUpliftResult:
    """Uplift, rework guardrail, and calibration metrics for one horology cohort."""

    cohort_id: str
    status_code: str
    control_count: int
    treatment_count: int
    control_mean_rate_error: float
    treatment_mean_rate_error: float
    rate_error_delta: float
    control_rework_rate: float
    treatment_rework_rate: float
    rework_rate_uplift: float
    welch_z_score: float
    guardrail_passed: bool
    brier_score: float
    ece: float


@dataclass(frozen=True)
class UpliftEvalSummary:
    """Aggregated offline evaluation report across multiple horology cohorts."""

    status_code: str
    cohort_results: tuple[CohortUpliftResult, ...]
    valid_cohort_count: int
    empty_cohort_count: int
    all_negative_count: int
    overall_rate_error_delta: float
    overall_rework_uplift: float
    guardrail_breach_cohorts: tuple[str, ...]
