"""Contracts for orthogonal vs mutually exclusive caliber layer arbitration."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

VALID_LAYER_MODES = frozenset({"orthogonal", "mutex"})


@dataclass(frozen=True)
class LayerCandidateExp:
    """Candidate experiment slot entering conflict arbitration."""

    exp_id: str
    layer_id: str
    layer_mode: str
    mutex_domain: str
    assigned_arm: str
    bucket_id: int
    priority_rank: int
    layer_weight: int
    status: str = "ACTIVE"

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> "LayerCandidateExp":
        mode = str(raw.get("layer_mode", "orthogonal")).lower()
        if mode not in VALID_LAYER_MODES:
            raise ValueError(f"Unsupported layer_mode '{mode}' for {raw.get('exp_id')}")
        exp_id = str(raw.get("exp_id", "")).strip()
        layer_id = str(raw.get("layer_id", "")).strip()
        if not exp_id or not layer_id:
            raise ValueError("exp_id and layer_id are required")
        return cls(
            exp_id=exp_id,
            layer_id=layer_id,
            layer_mode=mode,
            mutex_domain=str(raw.get("mutex_domain") or layer_id),
            assigned_arm=str(raw.get("assigned_arm", "control_baseline")),
            bucket_id=int(raw.get("bucket_id", 0)),
            priority_rank=int(raw.get("priority_rank", 100)),
            layer_weight=int(raw.get("layer_weight", 50)),
            status=str(raw.get("status", "ACTIVE")),
        )

    def sort_key(self) -> tuple[int, int, str]:
        """Total-order ranking key independent of candidate list insertion order."""
        return (self.priority_rank, -self.layer_weight, self.exp_id)


@dataclass(frozen=True)
class ConflictSuppression:
    """Record of an experiment suppressed by mutex priority or inactive status."""

    suppressed_exp_id: str
    winner_exp_id: str
    mutex_domain: str
    reason: str
    suppressed_priority: int
    winner_priority: int


@dataclass(frozen=True)
class ArbitratedLayerMatrix:
    """Order-invariant arbitration output across orthogonal and mutex horology layers."""

    config_hash: str
    selected_experiments: tuple[LayerCandidateExp, ...]
    orthogonal_slots: tuple[LayerCandidateExp, ...]
    mutex_winners: tuple[LayerCandidateExp, ...]
    suppressed_conflicts: tuple[ConflictSuppression, ...]
    primary_winner: LayerCandidateExp | None
    cache_hit: bool = False
    signature: str = ""


@dataclass(frozen=True)
class MatrixCacheStats:
    """Diagnostics for config_hash-scoped arbitration cache."""

    active_config_hash: str
    entry_count: int
    hits: int
    misses: int
    invalidations: int
    last_invalidated_reasons: tuple[str, ...] = field(default_factory=tuple)
