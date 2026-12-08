"""SHA-256 hash-chained ledger, config_hash summary cache, and atomic JSON export."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import uuid
from pathlib import Path
from typing import Any, Sequence

from watch_calib_ab.caliber_ortho_matrix.contracts import ArbitratedLayerMatrix
from watch_calib_ab.dispatch_adjudicator.contracts import (
    ADJUDICATION_EVENT_KIND,
    DispatchAdjudication,
    adjudication_to_dict,
)
from watch_calib_ab.exp_wal_store import HorologyExpWalStore
from watch_calib_ab.rework_cap_breaker.contracts import BreakerDecision
from watch_calib_ab.watch_req_router.contracts import RoutedDispatchDecision

from .contracts import (
    ChainVerificationResult,
    LedgerCacheStats,
    LedgerExportReceipt,
    LedgerRecord,
)


def verify_hash_chain(entries: Sequence[LedgerRecord | dict[str, Any]]) -> ChainVerificationResult:
    """Recompute SHA-256 links over ordered ledger entries to detect tampering."""
    expected_prev = "0" * 64
    checked = 0
    for item in entries:
        seq = int(item["seq"]) if isinstance(item, dict) else item.seq
        entry_id = str(item["entry_id"]) if isinstance(item, dict) else item.entry_id
        event_kind = str(item["event_kind"]) if isinstance(item, dict) else item.event_kind
        request_id = str(item["request_id"]) if isinstance(item, dict) else item.request_id
        exp_id = str(item["exp_id"]) if isinstance(item, dict) else item.exp_id
        arm = str(item["arm"]) if isinstance(item, dict) else item.arm
        config_hash = str(item["config_hash"]) if isinstance(item, dict) else item.config_hash
        payload = dict(item["payload"]) if isinstance(item, dict) else dict(item.payload)
        prev_hash = str(item["prev_hash"]) if isinstance(item, dict) else item.prev_hash
        entry_hash = str(item["entry_hash"]) if isinstance(item, dict) else item.entry_hash

        if prev_hash != expected_prev:
            return ChainVerificationResult(
                valid=False,
                checked_entries=checked,
                broken_seq=seq,
                failure_reason=f"prev_hash mismatch at seq={seq}",
            )
        canonical_payload = json.dumps(
            payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        )
        digest_input = f"{prev_hash}|{entry_id}|{event_kind}|{request_id}|{exp_id}|{arm}|{config_hash}|{canonical_payload}"
        recomputed = hashlib.sha256(digest_input.encode("utf-8")).hexdigest()
        if recomputed != entry_hash:
            return ChainVerificationResult(
                valid=False,
                checked_entries=checked,
                broken_seq=seq,
                failure_reason=f"entry_hash mismatch at seq={seq}",
            )
        expected_prev = entry_hash
        checked += 1

    return ChainVerificationResult(
        valid=True,
        checked_entries=checked,
        broken_seq=None,
        failure_reason="",
    )


class CaliberAbLedgerService:
    """Manages hash-chained A/B assignment and breaker receipts with atomic export."""

    def __init__(self, store: HorologyExpWalStore, initial_config_hash: str = "seed") -> None:
        self.store = store
        self._active_config_hash = initial_config_hash
        self._summary_cache: dict[str, dict[str, Any]] = {}
        self._hits = 0
        self._misses = 0
        self._invalidations = 0
        self._invalidation_log: list[str] = []

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    def invalidate_cache(self, new_config_hash: str, reason: str = "registry_update") -> int:
        """Clear ledger summary cache whenever config_hash transitions."""
        cleared = len(self._summary_cache)
        self._summary_cache.clear()
        self._active_config_hash = new_config_hash
        self._invalidations += 1
        self._invalidation_log.append(f"{new_config_hash}:{reason}")
        if len(self._invalidation_log) > 12:
            self._invalidation_log = self._invalidation_log[-12:]
        return cleared

    def cache_stats(self) -> LedgerCacheStats:
        return LedgerCacheStats(
            active_config_hash=self._active_config_hash,
            cached_summaries=len(self._summary_cache),
            hits=self._hits,
            misses=self._misses,
            invalidations=self._invalidations,
            invalidation_log=tuple(self._invalidation_log),
        )

    def _to_record(self, raw: dict[str, Any]) -> LedgerRecord:
        return LedgerRecord(
            seq=int(raw["seq"]),
            entry_id=str(raw["entry_id"]),
            event_kind=str(raw["event_kind"]),
            request_id=str(raw["request_id"]),
            exp_id=str(raw["exp_id"]),
            arm=str(raw["arm"]),
            config_hash=str(raw["config_hash"]),
            payload=dict(raw["payload"]),
            prev_hash=str(raw["prev_hash"]),
            entry_hash=str(raw["entry_hash"]),
            created_at_utc=int(raw["created_at_utc"]),
        )

    def record_assignment(
        self,
        routed: RoutedDispatchDecision,
        matrix: ArbitratedLayerMatrix,
        breaker: BreakerDecision | None = None,
    ) -> LedgerRecord:
        """Persist a hash-chained dispatch assignment voucher."""
        winner = matrix.primary_winner
        exp_id = winner.exp_id if winner else "control_baseline"
        assigned_arm = winner.assigned_arm if winner else "control_baseline"
        if breaker is not None and breaker.tripped:
            assigned_arm = breaker.fallback_arm
        payload = {
            "dispatcher_id": routed.request.dispatcher_id,
            "caliber_code": routed.request.caliber_spec.caliber_code,
            "complication": routed.request.caliber_spec.complication,
            "selected_exp_ids": [s.exp_id for s in matrix.selected_experiments],
            "suppressed_exp_ids": [c.suppressed_exp_id for c in matrix.suppressed_conflicts],
            "overlap_warning_count": len(routed.overlap_warnings),
            "breaker_tripped": bool(breaker and breaker.tripped),
            "ood_rejected": bool(breaker and breaker.ood_rejected),
        }
        entry_id = f"asg_{uuid.uuid4().hex[:16]}"
        row = self.store.append_ledger_entry(
            entry_id=entry_id,
            event_kind="AB_ASSIGNMENT",
            request_id=routed.request.request_id,
            exp_id=exp_id,
            arm=assigned_arm,
            config_hash=matrix.config_hash,
            payload=payload,
        )
        self._summary_cache.clear()
        return self._to_record(row)

    def record_dispatch_adjudication(
        self,
        adjudication: DispatchAdjudication,
        payload: dict[str, Any] | None = None,
    ) -> tuple[LedgerRecord, dict[str, Any]]:
        """Persist a full dispatch verdict sheet as a single hash-chain voucher.

        The store transaction enforces request-id idempotency and the pinned
        config version/hash guard, so a retried dispatch returns the original
        sheet and a config drift before commit rejects the old combination.
        """
        sheet = adjudication_to_dict(adjudication)
        final = adjudication.final_dispatch
        ledger_payload = payload or {
            "kind": "DISPATCH_ADJUDICATION_V1",
            "request_id": adjudication.request_id,
            "dispatcher_id": adjudication.dispatcher_id,
            "caliber_code": adjudication.caliber_code,
            "complication": adjudication.complication,
            "decision_status": adjudication.decision_status,
            "config_version": adjudication.config_version,
            "config_hash": adjudication.config_hash,
            "original_combo_hash": adjudication.original_combo_hash,
            "adopted_combo_hash": adjudication.adopted_combo_hash,
            "recommended_combo": list(adjudication.adopted_combo),
            "final_dispatch": dict(final),
            "adjudication": sheet,
        }
        outcome = self.store.commit_dispatch_adjudication(
            adjudication_id=adjudication.adjudication_id,
            request_id=adjudication.request_id,
            expected_config_version=adjudication.config_version,
            expected_config_hash=adjudication.config_hash,
            event_kind=ADJUDICATION_EVENT_KIND,
            exp_id=str(final.get("dispatch_exp_id") or "control_baseline"),
            arm=str(final.get("dispatch_arm") or "control_baseline"),
            ledger_payload=ledger_payload,
            sheet=sheet,
            original_combo_hash=adjudication.original_combo_hash,
            adopted_combo_hash=adjudication.adopted_combo_hash,
            decision_status=adjudication.decision_status,
            degraded_store=adjudication.degraded_store,
        )
        self._summary_cache.clear()
        ledger_row = outcome.get("ledger")
        if ledger_row is None:  # pragma: no cover - defensive
            raise RuntimeError("Adjudication commit did not return a ledger row")
        record = self._to_record(ledger_row)
        return record, {
            "replayed": bool(outcome.get("replayed")),
            "adjudication_row": outcome.get("adjudication"),
        }

    def get_adjudication_sheet(self, request_id: str) -> dict[str, Any] | None:
        """Return the stored adjudication row (sheet + cached response) by request id."""
        return self.store.get_adjudication_by_request_id(request_id)

    def save_adjudication_response(self, adjudication_id: str, response: dict[str, Any]) -> None:
        """Cache the exact API/pipeline response for an adjudication sheet."""
        self.store.save_adjudication_response(adjudication_id, response)

    def list_adjudications(self, limit: int = 100) -> list[dict[str, Any]]:
        """List stored adjudication sheets."""
        return self.store.list_adjudications(limit=limit)

    def record_breaker_trip(
        self,
        decision: BreakerDecision,
        request_id: str = "TELEMETRY_BATCH",
    ) -> LedgerRecord:
        """Persist a hash-chained rework circuit-breaker trip voucher."""
        payload = {
            "sample_size": decision.sample_size,
            "rework_count": decision.rework_count,
            "rework_rate": round(decision.rework_rate, 6),
            "baseline_rate": round(decision.baseline_rate, 6),
            "relative_uplift": round(decision.relative_uplift, 6),
            "free_energy": round(decision.free_energy, 6),
            "z_norm": round(decision.z_norm, 6),
            "trip_reasons": list(decision.trip_reasons),
            "action": decision.action,
        }
        entry_id = f"brk_{uuid.uuid4().hex[:16]}"
        row = self.store.append_ledger_entry(
            entry_id=entry_id,
            event_kind="BREAKER_TRIP" if decision.tripped else "BREAKER_CHECK",
            request_id=request_id,
            exp_id=decision.exp_id,
            arm=decision.fallback_arm if decision.tripped else "active_experiment",
            config_hash=decision.config_hash,
            payload=payload,
        )
        self._summary_cache.clear()
        return self._to_record(row)

    def list_entries(self, limit: int = 200) -> list[LedgerRecord]:
        return [self._to_record(r) for r in self.store.fetch_ledger_entries(limit=limit)]

    def verify_integrity(self, limit: int = 1000) -> ChainVerificationResult:
        entries = self.list_entries(limit=limit)
        return verify_hash_chain(entries)

    def summarize_by_config_hash(self, config_hash: str | None = None) -> dict[str, Any]:
        """Compute config_hash-cached aggregate counts over ledger entries."""
        active_hash = config_hash or self.store.get_status().config_hash
        if active_hash != self._active_config_hash:
            self.invalidate_cache(active_hash, reason="config_hash_drift")
        if active_hash in self._summary_cache:
            self._hits += 1
            cached = dict(self._summary_cache[active_hash])
            cached["cache_hit"] = True
            return cached

        self._misses += 1
        entries = self.list_entries(limit=2000)
        by_arm: dict[str, int] = {}
        by_kind: dict[str, int] = {}
        for entry in entries:
            by_arm[entry.arm] = by_arm.get(entry.arm, 0) + 1
            by_kind[entry.event_kind] = by_kind.get(entry.event_kind, 0) + 1
        integrity = verify_hash_chain(entries)
        summary = {
            "config_hash": active_hash,
            "total_entries": len(entries),
            "by_arm": by_arm,
            "by_kind": by_kind,
            "chain_valid": integrity.valid,
            "cache_hit": False,
        }
        self._summary_cache[active_hash] = dict(summary)
        return summary

    def export_atomic_json(self, destination_path: str | Path, limit: int = 2000) -> LedgerExportReceipt:
        """Atomically export ledger entries via temp-file write, flush, fsync, and os.replace."""
        dest = Path(destination_path)
        if dest.exists() and dest.is_dir():
            raise ValueError(f"Export destination cannot be a directory: {dest}")
        dest.parent.mkdir(parents=True, exist_ok=True)

        entries = self.store.fetch_ledger_entries(limit=limit)
        verification = verify_hash_chain(entries)
        status = self.store.get_status()
        document = {
            "config_hash": status.config_hash,
            "version": status.version,
            "chain_valid": verification.valid,
            "checked_entries": verification.checked_entries,
            "entries": entries,
        }
        encoded = json.dumps(document, indent=2, ensure_ascii=False, sort_keys=True).encode("utf-8")
        digest = hashlib.sha256(encoded).hexdigest()

        fd, tmp_name = tempfile.mkstemp(prefix=".ledger_tmp_", suffix=".json", dir=str(dest.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(str(tmp_path), str(dest))
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise

        return LedgerExportReceipt(
            export_path=str(dest),
            entry_count=len(entries),
            config_hash=status.config_hash,
            chain_valid=verification.valid,
            bytes_written=len(encoded),
            sha256_digest=digest,
        )
