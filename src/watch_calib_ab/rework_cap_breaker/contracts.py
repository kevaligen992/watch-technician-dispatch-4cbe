"""Contracts for 30-day rework circuit breaker and OOD free-energy guard."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class ReworkGuardrailPolicy:
    """Guardrail thresholds controlling breaker tripping and OOD rejection."""

    max_30d_rework_rate: float = 0.065
    max_relative_uplift: float = 0.02
    min_sample_size: int = 30
    baseline_rate: float = 0.032
    temperature: float = 1.35
    free_energy_threshold: float = -1.8
    z_norm_threshold: float = 4.2
    mean_rate_error: float = 1.85
    std_rate_error: float = 1.15
    mean_rework_days: float = 14.2
    std_rework_days: float = 4.5


@dataclass(frozen=True)
class BreakerDecision:
    """Result of 30-day rework guardrail and Helmholtz OOD evaluation."""

    exp_id: str
    config_hash: str
    sample_size: int
    rework_count: int
    rework_rate: float
    baseline_rate: float
    relative_uplift: float
    tripped: bool
    action: str
    fallback_arm: str
    trip_reasons: tuple[str, ...]
    probabilities: tuple[float, ...]
    logsumexp_val: float
    free_energy: float
    z_norm: float
    ood_rejected: bool
    cache_hit: bool = False


@dataclass(frozen=True)
class BreakerCacheStats:
    """Diagnostics for config_hash-keyed breaker cache."""

    active_config_hash: str
    entry_count: int
    hits: int
    misses: int
    invalidations: int
    last_reasons: tuple[str, ...] = field(default_factory=tuple)
