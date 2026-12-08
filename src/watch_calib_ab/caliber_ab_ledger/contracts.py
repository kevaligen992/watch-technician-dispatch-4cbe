"""Contracts for SHA-256 hash-chained A/B assignment and breaker-trip ledger."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class LedgerRecord:
    """Single immutable hash-chained record in the A/B dispatch ledger."""

    seq: int
    entry_id: str
    event_kind: str
    request_id: str
    exp_id: str
    arm: str
    config_hash: str
    payload: dict[str, Any]
    prev_hash: str
    entry_hash: str
    created_at_utc: int


@dataclass(frozen=True)
class ChainVerificationResult:
    """Result of full SHA-256 hash-chain continuity audit."""

    valid: bool
    checked_entries: int
    broken_seq: int | None
    failure_reason: str


@dataclass(frozen=True)
class LedgerExportReceipt:
    """Receipt returned after atomic temp-file fsync + os.replace JSON export."""

    export_path: str
    entry_count: int
    config_hash: str
    chain_valid: bool
    bytes_written: int
    sha256_digest: str


@dataclass(frozen=True)
class LedgerCacheStats:
    """Diagnostics for config_hash-keyed ledger summary cache."""

    active_config_hash: str
    cached_summaries: int
    hits: int
    misses: int
    invalidations: int
    invalidation_log: tuple[str, ...] = field(default_factory=tuple)
