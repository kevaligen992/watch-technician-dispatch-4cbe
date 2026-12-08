"""Contracts for WAL optimistic-lock experiment registry and cache invalidation."""

from __future__ import annotations

from dataclasses import dataclass, field

VALID_TRANSITION_ACTIONS = frozenset({"ROLLOUT", "TRIP", "ROLLBACK", "PAUSE"})

ACTION_TO_STATUS: dict[str, str] = {
    "ROLLOUT": "ACTIVE",
    "TRIP": "TRIPPED",
    "ROLLBACK": "ROLLED_BACK",
    "PAUSE": "PAUSED",
}


@dataclass(frozen=True)
class RegistryTransitionReceipt:
    """Result of an optimistic-lock experiment state transition and cache broadcast."""

    exp_id: str
    action: str
    new_status: str
    previous_version: int
    new_version: int
    config_hash: str
    reason: str
    invalidated_caches: dict[str, int]
    degraded_store: bool


@dataclass(frozen=True)
class CacheAlignmentReport:
    """Verification report checking config_hash alignment across downstream caches."""

    persisted_version: int
    persisted_config_hash: str
    matrix_config_hash: str
    breaker_config_hash: str
    ledger_config_hash: str
    all_aligned: bool
    mismatched_services: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class RegistryInventorySummary:
    """Aggregated experiment status distribution and store health diagnostics."""

    version: int
    config_hash: str
    total_experiments: int
    active_count: int
    tripped_count: int
    rolled_back_count: int
    paused_count: int
    degraded_mode: bool
    active_path: str
    fallback_reason: str
