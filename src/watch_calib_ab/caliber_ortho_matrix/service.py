"""Order-invariant conflict arbitration and config_hash cache for watch A/B layers."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Sequence

from watch_calib_ab.watch_req_router.contracts import LayerBucketSlot

from .contracts import (
    ArbitratedLayerMatrix,
    ConflictSuppression,
    LayerCandidateExp,
    MatrixCacheStats,
)


def slots_to_candidates(
    slots: Sequence[LayerBucketSlot],
    status_overrides: dict[str, str] | None = None,
) -> list[LayerCandidateExp]:
    """Convert router LayerBucketSlots into arbitration candidates."""
    candidates: list[LayerCandidateExp] = []
    for slot in slots:
        status = (status_overrides or {}).get(slot.exp_id, "ACTIVE")
        candidates.append(
            LayerCandidateExp(
                exp_id=slot.exp_id,
                layer_id=slot.layer_id,
                layer_mode=slot.layer_mode,
                mutex_domain=slot.mutex_domain,
                assigned_arm=slot.assigned_arm,
                bucket_id=slot.bucket_id,
                priority_rank=slot.priority_rank,
                layer_weight=slot.layer_weight,
                status=status,
            )
        )
    return candidates


def compute_candidate_signature(candidates: Sequence[LayerCandidateExp]) -> str:
    """Order-invariant digest over candidate set for deterministic caching."""
    canonical = sorted(
        (
            {
                "exp_id": c.exp_id,
                "layer_id": c.layer_id,
                "layer_mode": c.layer_mode,
                "mutex_domain": c.mutex_domain,
                "assigned_arm": c.assigned_arm,
                "bucket_id": c.bucket_id,
                "priority_rank": c.priority_rank,
                "layer_weight": c.layer_weight,
                "status": c.status,
            }
            for c in candidates
        ),
        key=lambda row: (row["priority_rank"], -row["layer_weight"], row["exp_id"], row["layer_id"]),
    )
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:20]


class CaliberOrthoMatrixService:
    """Arbitrates orthogonal vs mutually exclusive layers with config_hash cache invalidation."""

    def __init__(self, initial_config_hash: str = "seed") -> None:
        self._active_config_hash = initial_config_hash
        self._cache: dict[tuple[str, str], ArbitratedLayerMatrix] = {}
        self._hits = 0
        self._misses = 0
        self._invalidations = 0
        self._invalidation_reasons: list[str] = []

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    def invalidate_cache(self, new_config_hash: str, reason: str = "registry_update") -> int:
        """Clear cached arbitration matrices when config_hash advances."""
        removed = len(self._cache)
        self._cache.clear()
        self._active_config_hash = new_config_hash
        self._invalidations += 1
        self._invalidation_reasons.append(f"{new_config_hash}:{reason}")
        if len(self._invalidation_reasons) > 12:
            self._invalidation_reasons = self._invalidation_reasons[-12:]
        return removed

    def cache_stats(self) -> MatrixCacheStats:
        return MatrixCacheStats(
            active_config_hash=self._active_config_hash,
            entry_count=len(self._cache),
            hits=self._hits,
            misses=self._misses,
            invalidations=self._invalidations,
            last_invalidated_reasons=tuple(self._invalidation_reasons),
        )

    def arbitrate(
        self,
        candidates: Sequence[LayerCandidateExp | dict[str, Any]],
        config_hash: str | None = None,
    ) -> ArbitratedLayerMatrix:
        """Arbitrate active layers deterministically independent of candidate input ordering."""
        effective_hash = config_hash or self._active_config_hash
        if effective_hash != self._active_config_hash:
            self.invalidate_cache(effective_hash, reason="config_hash_drift")

        normalized: list[LayerCandidateExp] = [
            item if isinstance(item, LayerCandidateExp) else LayerCandidateExp.from_mapping(item)
            for item in candidates
        ]
        if not normalized:
            raise ValueError("At least one candidate experiment is required for arbitration")

        signature = compute_candidate_signature(normalized)
        cache_key = (effective_hash, signature)
        cached = self._cache.get(cache_key)
        if cached is not None:
            self._hits += 1
            return ArbitratedLayerMatrix(
                config_hash=cached.config_hash,
                selected_experiments=cached.selected_experiments,
                orthogonal_slots=cached.orthogonal_slots,
                mutex_winners=cached.mutex_winners,
                suppressed_conflicts=cached.suppressed_conflicts,
                primary_winner=cached.primary_winner,
                cache_hit=True,
                signature=cached.signature,
            )

        self._misses += 1
        ordered = sorted(normalized, key=lambda c: c.sort_key())

        suppressed: list[ConflictSuppression] = []
        active_candidates: list[LayerCandidateExp] = []
        for cand in ordered:
            if cand.status != "ACTIVE":
                suppressed.append(
                    ConflictSuppression(
                        suppressed_exp_id=cand.exp_id,
                        winner_exp_id="control_baseline",
                        mutex_domain=cand.mutex_domain,
                        reason=f"INACTIVE_STATUS_{cand.status}",
                        suppressed_priority=cand.priority_rank,
                        winner_priority=0,
                    )
                )
            else:
                active_candidates.append(cand)

        mutex_groups: dict[str, list[LayerCandidateExp]] = {}
        ortho_groups: dict[str, list[LayerCandidateExp]] = {}
        for cand in active_candidates:
            if cand.layer_mode == "mutex":
                mutex_groups.setdefault(cand.mutex_domain, []).append(cand)
            else:
                ortho_groups.setdefault(cand.layer_id, []).append(cand)

        mutex_winners: list[LayerCandidateExp] = []
        for domain in sorted(mutex_groups):
            group = sorted(mutex_groups[domain], key=lambda c: c.sort_key())
            winner = group[0]
            mutex_winners.append(winner)
            for loser in group[1:]:
                suppressed.append(
                    ConflictSuppression(
                        suppressed_exp_id=loser.exp_id,
                        winner_exp_id=winner.exp_id,
                        mutex_domain=domain,
                        reason="MUTEX_PRIORITY_OVERRIDDEN",
                        suppressed_priority=loser.priority_rank,
                        winner_priority=winner.priority_rank,
                    )
                )

        orthogonal_slots: list[LayerCandidateExp] = []
        for layer_id in sorted(ortho_groups):
            layer_cands = sorted(ortho_groups[layer_id], key=lambda c: c.sort_key())
            winner = layer_cands[0]
            orthogonal_slots.append(winner)
            for secondary in layer_cands[1:]:
                suppressed.append(
                    ConflictSuppression(
                        suppressed_exp_id=secondary.exp_id,
                        winner_exp_id=winner.exp_id,
                        mutex_domain=secondary.mutex_domain,
                        reason="SAME_LAYER_PRIORITY_OVERRIDDEN",
                        suppressed_priority=secondary.priority_rank,
                        winner_priority=winner.priority_rank,
                    )
                )

        selected = sorted(mutex_winners + orthogonal_slots, key=lambda c: c.sort_key())
        primary_winner = selected[0] if selected else None

        result = ArbitratedLayerMatrix(
            config_hash=effective_hash,
            selected_experiments=tuple(selected),
            orthogonal_slots=tuple(sorted(orthogonal_slots, key=lambda c: c.sort_key())),
            mutex_winners=tuple(sorted(mutex_winners, key=lambda c: c.sort_key())),
            suppressed_conflicts=tuple(
                sorted(
                    suppressed,
                    key=lambda s: (s.winner_priority, s.suppressed_priority, s.suppressed_exp_id),
                )
            ),
            primary_winner=primary_winner,
            cache_hit=False,
            signature=signature,
        )
        self._cache[cache_key] = result
        return result
