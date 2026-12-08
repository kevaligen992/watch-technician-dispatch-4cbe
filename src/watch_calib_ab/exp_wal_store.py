"""SQLite WAL persistence engine with BEGIN IMMEDIATE optimistic locking and fallback path recovery."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def build_ledger_entry_hash(
    prev_hash: str,
    entry_id: str,
    event_kind: str,
    request_id: str,
    exp_id: str,
    arm: str,
    config_hash: str,
    canonical_payload: str,
) -> str:
    """Compute the SHA-256 hash-link digest for one ledger row."""
    digest_input = (
        f"{prev_hash}|{entry_id}|{event_kind}|{request_id}|"
        f"{exp_id}|{arm}|{config_hash}|{canonical_payload}"
    )
    return hashlib.sha256(digest_input.encode("utf-8")).hexdigest()


class StaleVersionError(RuntimeError):
    """Raised when optimistic expected_version mismatches persisted state version."""

    def __init__(self, expected_version: int, actual_version: int) -> None:
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"Stale config version: expected={expected_version}, actual={actual_version}"
        )


class DispatchConfigConflictError(StaleVersionError):
    """Raised when a pinned dispatch combo's config changed before it was recorded.

    The not-yet-ledgered old-version combination is rejected at the atomic commit
    point so it can never take effect.  Carries both version and config_hash
    snapshots for the HTTP 409 mapping and retry orchestration.
    """

    def __init__(
        self,
        expected_config_version: int,
        actual_version: int,
        expected_config_hash: str = "",
        actual_config_hash: str = "",
    ) -> None:
        self.expected_config_version = int(expected_config_version)
        self.expected_version = int(expected_config_version)
        self.actual_version = int(actual_version)
        self.expected_config_hash = expected_config_hash
        self.actual_config_hash = actual_config_hash
        super().__init__(self.expected_version, self.actual_version)
        self.message = (
            "Dispatch combo config drifted before commit: "
            f"expected_version={self.expected_version}({expected_config_hash[:12]}), "
            f"actual_version={self.actual_version}({actual_config_hash[:12]})"
        )

    def __str__(self) -> str:
        return self.message


@dataclass(frozen=True)
class StoreStatus:
    """Snapshot of the active SQLite WAL store state."""

    requested_path: str
    active_path: str
    degraded_mode: bool
    fallback_reason: str
    version: int
    config_hash: str
    experiment_count: int
    ledger_count: int


def compute_config_hash(
    version: int,
    experiments: list[dict[str, Any]],
    salt_seed: str = "horology-dispatch-2026-v1",
) -> str:
    """Compute canonical SHA-256 config_hash over experiment states and version."""
    ordered = sorted(
        (
            {
                "exp_id": str(item.get("exp_id", "")),
                "layer_id": str(item.get("layer_id", "")),
                "status": str(item.get("status", "")),
                "treatment_arm": str(item.get("treatment_arm", "")),
                "trip_reason": str(item.get("trip_reason", "")),
            }
            for item in experiments
        ),
        key=lambda row: row["exp_id"],
    )
    material = json.dumps(
        {"version": version, "salt_seed": salt_seed, "experiments": ordered},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]


class HorologyExpWalStore:
    """Thread-safe SQLite WAL store supporting optimistic locking and degraded path fallback."""

    def __init__(self, db_path: str | Path, salt_seed: str = "horology-dispatch-2026-v1") -> None:
        self.requested_path = str(db_path)
        self.salt_seed = salt_seed
        self.degraded_mode = False
        self.fallback_reason = ""
        self.active_path = self._resolve_writable_db_path(Path(db_path))
        self._init_schema()

    def _resolve_writable_db_path(self, target: Path) -> str:
        """Open target SQLite path or fall back to temp storage if parent path is blocked."""
        if str(target) == ":memory:":
            return ":memory:"
        try:
            parent = target.parent
            if parent.exists() and not parent.is_dir():
                raise NotADirectoryError(f"Parent path is a regular file: {parent}")
            for ancestor in parent.parents:
                if ancestor.exists() and not ancestor.is_dir():
                    raise NotADirectoryError(f"Ancestor path is a regular file: {ancestor}")
            parent.mkdir(parents=True, exist_ok=True)
            probe_conn = sqlite3.connect(str(target), timeout=3.0, isolation_level=None)
            try:
                probe_conn.execute("PRAGMA journal_mode=WAL")
                probe_conn.execute("CREATE TABLE IF NOT EXISTS _probe_init (id INTEGER PRIMARY KEY)")
            finally:
                probe_conn.close()
            return str(target)
        except (OSError, sqlite3.Error) as exc:
            digest = hashlib.sha256(str(target).encode("utf-8")).hexdigest()[:12]
            fallback = Path(tempfile.gettempdir()) / f"watch_calib_ab_fallback_{digest}_{os.getpid()}.sqlite3"
            self.degraded_mode = True
            self.fallback_reason = f"{type(exc).__name__}: {exc}"
            return str(fallback)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.active_path, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=3000")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS exp_config_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    version INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    updated_at_utc INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS experiments (
                    exp_id TEXT PRIMARY KEY,
                    layer_id TEXT NOT NULL,
                    treatment_arm TEXT NOT NULL,
                    control_arm TEXT NOT NULL,
                    status TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    trip_reason TEXT NOT NULL DEFAULT '',
                    updated_at_utc INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ab_ledger (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    entry_id TEXT UNIQUE NOT NULL,
                    event_kind TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    exp_id TEXT NOT NULL,
                    arm TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL,
                    created_at_utc INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS telemetry_snapshots (
                    snapshot_id TEXT PRIMARY KEY,
                    exp_id TEXT NOT NULL,
                    sample_size INTEGER NOT NULL,
                    rework_rate REAL NOT NULL,
                    mean_rate_error REAL NOT NULL,
                    status TEXT NOT NULL,
                    created_at_utc INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dispatch_adjudications (
                    adjudication_id TEXT PRIMARY KEY,
                    request_id TEXT NOT NULL UNIQUE,
                    config_version INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    original_combo_hash TEXT NOT NULL DEFAULT '',
                    adopted_combo_hash TEXT NOT NULL DEFAULT '',
                    decision_status TEXT NOT NULL,
                    degraded_store INTEGER NOT NULL DEFAULT 0,
                    sheet_json TEXT NOT NULL,
                    response_json TEXT,
                    ledger_seq INTEGER,
                    ledger_entry_id TEXT,
                    entry_hash TEXT,
                    created_at_utc INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_dispatch_adjudications_request "
                "ON dispatch_adjudications(request_id)"
            )
            row = conn.execute("SELECT version, config_hash FROM exp_config_state WHERE id = 1").fetchone()
            if row is None:
                now = int(time.time())
                init_hash = compute_config_hash(1, [], self.salt_seed)
                conn.execute(
                    "INSERT INTO exp_config_state (id, version, config_hash, updated_at_utc) VALUES (1, 1, ?, ?)",
                    (init_hash, now),
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def seed_experiments(self, experiments: list[dict[str, Any]]) -> StoreStatus:
        """Idempotently populate seed experiments if the registry table is empty."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT COUNT(*) AS cnt FROM experiments").fetchone()["cnt"]
            state = conn.execute("SELECT version, config_hash FROM exp_config_state WHERE id = 1").fetchone()
            version = int(state["version"])
            if existing == 0 and experiments:
                now = int(time.time())
                cfg_hash = compute_config_hash(version, experiments, self.salt_seed)
                for exp in experiments:
                    conn.execute(
                        """
                        INSERT INTO experiments (
                            exp_id, layer_id, treatment_arm, control_arm,
                            status, version, config_hash, trip_reason, updated_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(exp["exp_id"]),
                            str(exp["layer_id"]),
                            str(exp["treatment_arm"]),
                            str(exp.get("control_arm", "control_baseline")),
                            str(exp.get("status", "ACTIVE")),
                            version,
                            cfg_hash,
                            str(exp.get("trip_reason", "")),
                            now,
                        ),
                    )
                conn.execute(
                    "UPDATE exp_config_state SET config_hash = ?, updated_at_utc = ? WHERE id = 1",
                    (cfg_hash, now),
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
        return self.get_status()

    def get_status(self) -> StoreStatus:
        """Return current persisted version, config_hash, and table row counts."""
        conn = self._connect()
        try:
            state = conn.execute("SELECT version, config_hash FROM exp_config_state WHERE id = 1").fetchone()
            exp_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM experiments").fetchone()["cnt"]
            ledger_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM ab_ledger").fetchone()["cnt"]
            return StoreStatus(
                requested_path=self.requested_path,
                active_path=self.active_path,
                degraded_mode=self.degraded_mode,
                fallback_reason=self.fallback_reason,
                version=int(state["version"]),
                config_hash=str(state["config_hash"]),
                experiment_count=int(exp_cnt),
                ledger_count=int(ledger_cnt),
            )
        finally:
            conn.close()

    def list_experiments(self) -> list[dict[str, Any]]:
        """List all persisted experiment records ordered by exp_id."""
        conn = self._connect()
        try:
            rows = conn.execute("SELECT * FROM experiments ORDER BY exp_id ASC").fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def get_experiment(self, exp_id: str) -> dict[str, Any] | None:
        """Fetch a single experiment record by exp_id."""
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM experiments WHERE exp_id = ?", (exp_id,)).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()

    def transition_experiment_status(
        self,
        exp_id: str,
        new_status: str,
        expected_version: int,
        reason: str = "",
        treatment_arm: str | None = None,
        layer_id: str | None = None,
    ) -> dict[str, Any]:
        """Atomically transition experiment status using BEGIN IMMEDIATE optimistic version lock."""
        now = int(time.time())
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            state = conn.execute("SELECT version, config_hash FROM exp_config_state WHERE id = 1").fetchone()
            current_version = int(state["version"])
            if expected_version != current_version:
                conn.execute("ROLLBACK")
                raise StaleVersionError(expected_version, current_version)
            next_version = current_version + 1
            existing = conn.execute("SELECT * FROM experiments WHERE exp_id = ?", (exp_id,)).fetchone()
            if existing is None:
                if not layer_id or not treatment_arm:
                    conn.execute("ROLLBACK")
                    raise KeyError(f"Unknown experiment '{exp_id}' and missing layer_id/treatment_arm")
                conn.execute(
                    """
                    INSERT INTO experiments (
                        exp_id, layer_id, treatment_arm, control_arm,
                        status, version, config_hash, trip_reason, updated_at_utc
                    ) VALUES (?, ?, ?, 'control_baseline', ?, ?, '', ?, ?)
                    """,
                    (exp_id, layer_id, treatment_arm, new_status, next_version, reason, now),
                )
            else:
                conn.execute(
                    """
                    UPDATE experiments
                    SET status = ?, version = ?, trip_reason = ?, updated_at_utc = ?
                    WHERE exp_id = ?
                    """,
                    (new_status, next_version, reason, now, exp_id),
                )
            all_rows = [dict(r) for r in conn.execute("SELECT * FROM experiments ORDER BY exp_id ASC").fetchall()]
            new_hash = compute_config_hash(next_version, all_rows, self.salt_seed)
            conn.execute(
                "UPDATE experiments SET config_hash = ? WHERE exp_id = ?",
                (new_hash, exp_id),
            )
            conn.execute(
                "UPDATE exp_config_state SET version = ?, config_hash = ?, updated_at_utc = ? WHERE id = 1",
                (next_version, new_hash, now),
            )
            conn.execute("COMMIT")
            updated = self.get_experiment(exp_id)
            return {
                "exp_id": exp_id,
                "previous_version": current_version,
                "new_version": next_version,
                "config_hash": new_hash,
                "status": new_status,
                "reason": reason,
                "experiment": updated,
            }
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def append_ledger_entry(
        self,
        entry_id: str,
        event_kind: str,
        request_id: str,
        exp_id: str,
        arm: str,
        config_hash: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Append a SHA-256 hash-chained row into ab_ledger inside BEGIN IMMEDIATE."""
        now = int(time.time())
        canonical_payload = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            last = conn.execute("SELECT entry_hash FROM ab_ledger ORDER BY seq DESC LIMIT 1").fetchone()
            prev_hash = str(last["entry_hash"]) if last is not None else "0" * 64
            entry_hash = build_ledger_entry_hash(
                prev_hash, entry_id, event_kind, request_id, exp_id, arm, config_hash, canonical_payload
            )
            conn.execute(
                """
                INSERT INTO ab_ledger (
                    entry_id, event_kind, request_id, exp_id, arm,
                    config_hash, payload_json, prev_hash, entry_hash, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry_id,
                    event_kind,
                    request_id,
                    exp_id,
                    arm,
                    config_hash,
                    canonical_payload,
                    prev_hash,
                    entry_hash,
                    now,
                ),
            )
            seq_row = conn.execute("SELECT seq FROM ab_ledger WHERE entry_id = ?", (entry_id,)).fetchone()
            conn.execute("COMMIT")
            return {
                "seq": int(seq_row["seq"]),
                "entry_id": entry_id,
                "event_kind": event_kind,
                "request_id": request_id,
                "exp_id": exp_id,
                "arm": arm,
                "config_hash": config_hash,
                "payload": payload,
                "prev_hash": prev_hash,
                "entry_hash": entry_hash,
                "created_at_utc": now,
            }
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def _ledger_row_from_db(self, row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["payload"] = json.loads(item.pop("payload_json"))
        return item

    def commit_dispatch_adjudication(
        self,
        *,
        adjudication_id: str,
        request_id: str,
        expected_config_version: int,
        expected_config_hash: str,
        event_kind: str,
        exp_id: str,
        arm: str,
        ledger_payload: dict[str, Any],
        sheet: dict[str, Any],
        original_combo_hash: str = "",
        adopted_combo_hash: str = "",
        decision_status: str = "",
        degraded_store: bool = False,
    ) -> dict[str, Any]:
        """Atomically persist an adjudication sheet and its hash-chain voucher.

        Inside one ``BEGIN IMMEDIATE`` transaction this method enforces, in
        order:

        1. **Idempotency** -- a completed adjudication for the normalized
           ``request_id`` is returned untouched (no extra ledger row);
        2. **Config pinning** -- the combo's pinned ``(version, config_hash)``
           must equal the persisted config state at commit time; a concurrent
           config update makes the old un-recorded combo raise
           :class:`DispatchConfigConflictError` with zero writes;
        3. **Hash-chain append** -- the adjudication voucher is linked to the
           previous ledger head exactly like every other ledger entry.
        """
        now = int(time.time())
        canonical_payload = json.dumps(
            ledger_payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        )
        sheet_json = json.dumps(sheet, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        entry_id = f"adj_{uuid.uuid4().hex[:16]}"
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")

            existing = conn.execute(
                "SELECT * FROM dispatch_adjudications WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if existing is not None:
                conn.execute("COMMIT")
                adj_row = dict(existing)
                adj_row["sheet"] = json.loads(adj_row.pop("sheet_json"))
                response_raw = adj_row.pop("response_json", None)
                adj_row["response"] = json.loads(response_raw) if response_raw else None
                ledger_row = None
                if adj_row.get("ledger_entry_id"):
                    led = conn.execute(
                        "SELECT * FROM ab_ledger WHERE entry_id = ?",
                        (adj_row["ledger_entry_id"],),
                    ).fetchone()
                    if led is not None:
                        ledger_row = self._ledger_row_from_db(led)
                return {"replayed": True, "adjudication": adj_row, "ledger": ledger_row}

            state = conn.execute(
                "SELECT version, config_hash FROM exp_config_state WHERE id = 1"
            ).fetchone()
            current_version = int(state["version"])
            current_hash = str(state["config_hash"])
            if (
                int(expected_config_version) != current_version
                or str(expected_config_hash) != current_hash
            ):
                conn.execute("ROLLBACK")
                raise DispatchConfigConflictError(
                    expected_config_version=int(expected_config_version),
                    actual_version=current_version,
                    expected_config_hash=str(expected_config_hash),
                    actual_config_hash=current_hash,
                )

            last = conn.execute(
                "SELECT entry_hash FROM ab_ledger ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            prev_hash = str(last["entry_hash"]) if last is not None else "0" * 64
            entry_hash = build_ledger_entry_hash(
                prev_hash,
                entry_id,
                event_kind,
                request_id,
                exp_id,
                arm,
                str(expected_config_hash),
                canonical_payload,
            )
            conn.execute(
                """
                INSERT INTO ab_ledger (
                    entry_id, event_kind, request_id, exp_id, arm,
                    config_hash, payload_json, prev_hash, entry_hash, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry_id,
                    event_kind,
                    request_id,
                    exp_id,
                    arm,
                    str(expected_config_hash),
                    canonical_payload,
                    prev_hash,
                    entry_hash,
                    now,
                ),
            )
            seq_row = conn.execute(
                "SELECT seq FROM ab_ledger WHERE entry_id = ?", (entry_id,)
            ).fetchone()
            ledger_seq = int(seq_row["seq"])

            conn.execute(
                """
                INSERT INTO dispatch_adjudications (
                    adjudication_id, request_id, config_version, config_hash,
                    original_combo_hash, adopted_combo_hash, decision_status,
                    degraded_store, sheet_json, response_json,
                    ledger_seq, ledger_entry_id, entry_hash, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)
                """,
                (
                    adjudication_id,
                    request_id,
                    int(expected_config_version),
                    str(expected_config_hash),
                    original_combo_hash,
                    adopted_combo_hash,
                    decision_status,
                    1 if degraded_store else 0,
                    sheet_json,
                    ledger_seq,
                    entry_id,
                    entry_hash,
                    now,
                ),
            )
            conn.execute("COMMIT")

            ledger_db_row = conn.execute(
                "SELECT * FROM ab_ledger WHERE entry_id = ?", (entry_id,)
            ).fetchone()
            ledger_row = self._ledger_row_from_db(ledger_db_row)
            adj_row = self.get_adjudication_by_request_id(request_id)
            return {"replayed": False, "adjudication": adj_row, "ledger": ledger_row}
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def save_adjudication_response(self, adjudication_id: str, response: dict[str, Any]) -> None:
        """Cache the exact pipeline response alongside the authoritative sheet."""
        encoded = json.dumps(response, ensure_ascii=False, separators=(",", ":"))
        conn = self._connect()
        try:
            conn.execute(
                "UPDATE dispatch_adjudications SET response_json = ? WHERE adjudication_id = ?",
                (encoded, adjudication_id),
            )
        finally:
            conn.close()

    def get_adjudication_by_request_id(self, request_id: str) -> dict[str, Any] | None:
        """Fetch the stored adjudication sheet (with parsed JSON) for a request."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM dispatch_adjudications WHERE request_id = ?",
                (str(request_id),),
            ).fetchone()
            if row is None:
                return None
            item = dict(row)
            item["sheet"] = json.loads(item.pop("sheet_json"))
            response_raw = item.pop("response_json", None)
            item["response"] = json.loads(response_raw) if response_raw else None
            item["degraded_store"] = bool(item.get("degraded_store"))
            return item
        finally:
            conn.close()

    def list_adjudications(self, limit: int = 100) -> list[dict[str, Any]]:
        """List adjudication summaries ordered by creation."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM dispatch_adjudications ORDER BY created_at_utc ASC, rowid ASC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            result: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row)
                item["sheet"] = json.loads(item.pop("sheet_json"))
                response_raw = item.pop("response_json", None)
                item["response"] = json.loads(response_raw) if response_raw else None
                item["degraded_store"] = bool(item.get("degraded_store"))
                result.append(item)
            return result
        finally:
            conn.close()

    def fetch_ledger_entries(self, limit: int = 200) -> list[dict[str, Any]]:
        """Read ordered ledger entries from ab_ledger."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM ab_ledger ORDER BY seq ASC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            result: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row)
                item["payload"] = json.loads(item.pop("payload_json"))
                result.append(item)
            return result
        finally:
            conn.close()

    def get_ledger_entry(self, entry_id: str) -> dict[str, Any] | None:
        """Fetch a single ledger row by its unique entry_id."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM ab_ledger WHERE entry_id = ?", (str(entry_id),)
            ).fetchone()
            if row is None:
                return None
            item = dict(row)
            item["payload"] = json.loads(item.pop("payload_json"))
            return item
        finally:
            conn.close()

    def record_telemetry_snapshot(
        self,
        snapshot_id: str,
        exp_id: str,
        sample_size: int,
        rework_rate: float,
        mean_rate_error: float,
        status: str,
    ) -> None:
        """Persist a 30-day rework telemetry snapshot for auditing."""
        now = int(time.time())
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT OR REPLACE INTO telemetry_snapshots (
                    snapshot_id, exp_id, sample_size, rework_rate, mean_rate_error, status, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (snapshot_id, exp_id, sample_size, rework_rate, mean_rate_error, status, now),
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()
