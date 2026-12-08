"""SQLite WAL BEGIN IMMEDIATE experiment registry with downstream cache invalidation."""

from __future__ import annotations

from typing import Any, Sequence

from watch_calib_ab.caliber_ab_ledger.service import CaliberAbLedgerService
from watch_calib_ab.caliber_ortho_matrix.service import CaliberOrthoMatrixService
from watch_calib_ab.exp_wal_store import HorologyExpWalStore, StoreStatus
from watch_calib_ab.rework_cap_breaker.contracts import BreakerDecision
from watch_calib_ab.rework_cap_breaker.service import ReworkCapBreakerService

from .contracts import (
    ACTION_TO_STATUS,
    CacheAlignmentReport,
    RegistryInventorySummary,
    RegistryTransitionReceipt,
    VALID_TRANSITION_ACTIONS,
)


class WatchExpRegistryService:
    """Coordinates versioned experiment rollout/trip/rollback and downstream cache invalidation."""

    def __init__(
        self,
        store: HorologyExpWalStore,
        matrix_service: CaliberOrthoMatrixService,
        breaker_service: ReworkCapBreakerService,
        ledger_service: CaliberAbLedgerService,
    ) -> None:
        self.store = store
        self.matrix_service = matrix_service
        self.breaker_service = breaker_service
        self.ledger_service = ledger_service

    def bootstrap_seed(self, seed_experiments: Sequence[dict[str, Any]]) -> StoreStatus:
        """Seed initial experiments into WAL store and align downstream config_hash."""
        status = self.store.seed_experiments(list(seed_experiments))
        self.broadcast_invalidation(status.config_hash, reason="bootstrap_seed")
        return status

    def current_status(self) -> StoreStatus:
        return self.store.get_status()

    def list_experiments(self) -> list[dict[str, Any]]:
        return self.store.list_experiments()

    def get_experiment(self, exp_id: str) -> dict[str, Any] | None:
        return self.store.get_experiment(exp_id)

    def status_overrides(self) -> dict[str, str]:
        """Map exp_id -> persisted status from WAL store."""
        return {str(row["exp_id"]): str(row["status"]) for row in self.store.list_experiments()}

    def broadcast_invalidation(self, new_config_hash: str, reason: str) -> dict[str, int]:
        """Invalidate caches in caliber_ortho_matrix, rework_cap_breaker, and caliber_ab_ledger."""
        cleared_matrix = self.matrix_service.invalidate_cache(new_config_hash, reason=reason)
        cleared_breaker = self.breaker_service.invalidate_cache(new_config_hash, reason=reason)
        cleared_ledger = self.ledger_service.invalidate_cache(new_config_hash, reason=reason)
        return {
            "caliber_ortho_matrix": cleared_matrix,
            "rework_cap_breaker": cleared_breaker,
            "caliber_ab_ledger": cleared_ledger,
        }

    def verify_cache_alignment(self) -> CacheAlignmentReport:
        """Verify persisted config_hash matches all three downstream cached services."""
        status = self.store.get_status()
        target = status.config_hash
        m_hash = self.matrix_service.active_config_hash
        b_hash = self.breaker_service.active_config_hash
        l_hash = self.ledger_service.active_config_hash
        mismatched: list[str] = []
        if m_hash != target:
            mismatched.append("caliber_ortho_matrix")
        if b_hash != target:
            mismatched.append("rework_cap_breaker")
        if l_hash != target:
            mismatched.append("caliber_ab_ledger")
        return CacheAlignmentReport(
            persisted_version=status.version,
            persisted_config_hash=target,
            matrix_config_hash=m_hash,
            breaker_config_hash=b_hash,
            ledger_config_hash=l_hash,
            all_aligned=len(mismatched) == 0,
            mismatched_services=tuple(mismatched),
        )

    def summarize_inventory(self) -> RegistryInventorySummary:
        """Summarize experiment lifecycle counts alongside WAL store health."""
        status = self.store.get_status()
        exps = self.store.list_experiments()
        active_cnt = sum(1 for row in exps if row.get("status") == "ACTIVE")
        tripped_cnt = sum(1 for row in exps if row.get("status") == "TRIPPED")
        rolled_back_cnt = sum(1 for row in exps if row.get("status") == "ROLLED_BACK")
        paused_cnt = sum(1 for row in exps if row.get("status") == "PAUSED")
        return RegistryInventorySummary(
            version=status.version,
            config_hash=status.config_hash,
            total_experiments=len(exps),
            active_count=active_cnt,
            tripped_count=tripped_cnt,
            rolled_back_count=rolled_back_cnt,
            paused_count=paused_cnt,
            degraded_mode=status.degraded_mode,
            active_path=status.active_path,
            fallback_reason=status.fallback_reason,
        )

    def transition(
        self,
        exp_id: str,
        action: str,
        expected_version: int,
        reason: str = "",
        treatment_arm: str | None = None,
        layer_id: str | None = None,
    ) -> RegistryTransitionReceipt:
        """Execute optimistic-locked rollout/trip/rollback and broadcast cache invalidation."""
        action_upper = str(action).strip().upper()
        if action_upper not in VALID_TRANSITION_ACTIONS:
            raise ValueError(
                f"Invalid transition action '{action}'; expected one of {sorted(VALID_TRANSITION_ACTIONS)}"
            )
        new_status = ACTION_TO_STATUS[action_upper]
        outcome = self.store.transition_experiment_status(
            exp_id=exp_id,
            new_status=new_status,
            expected_version=int(expected_version),
            reason=reason,
            treatment_arm=treatment_arm,
            layer_id=layer_id,
        )
        new_hash = str(outcome["config_hash"])
        invalidated = self.broadcast_invalidation(
            new_hash,
            reason=f"{action_upper}:{exp_id}",
        )
        store_state = self.store.get_status()
        return RegistryTransitionReceipt(
            exp_id=exp_id,
            action=action_upper,
            new_status=new_status,
            previous_version=int(outcome["previous_version"]),
            new_version=int(outcome["new_version"]),
            config_hash=new_hash,
            reason=reason,
            invalidated_caches=invalidated,
            degraded_store=store_state.degraded_mode,
        )

    def apply_breaker_trips(
        self,
        decisions: Sequence[BreakerDecision],
    ) -> list[RegistryTransitionReceipt]:
        """Persist any tripped breaker decisions into the registry using current WAL version."""
        receipts: list[RegistryTransitionReceipt] = []
        for decision in decisions:
            if not decision.tripped:
                continue
            existing = self.store.get_experiment(decision.exp_id)
            if existing is None or existing.get("status") == "TRIPPED":
                continue
            current_ver = self.store.get_status().version
            reason_str = ",".join(decision.trip_reasons) or "REWORK_GUARDRAIL_TRIPPED"
            receipt = self.transition(
                exp_id=decision.exp_id,
                action="TRIP",
                expected_version=current_ver,
                reason=reason_str,
            )
            self.ledger_service.record_breaker_trip(decision, request_id="REGISTRY_AUTO_TRIP")
            receipts.append(receipt)
        return receipts
