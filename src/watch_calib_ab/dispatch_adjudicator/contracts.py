"""Contracts and domain primitives for the watch dispatch adjudication sheet.

The adjudication layer sits on top of orthogonal/mutex arbitration and turns the
raw arbitrated layer set into the *actually adopted* recommendation combination.
For every hit layer it records:

* the layer's original arbitration outcome (experiment + bucket arm),
* the per-layer rework guardrail evidence (risk score and timing deviation),
* the disposition (kept / direct guardrail rollback / cascade rollback / baseline),
* the basis (numeric checks, thresholds, dependency attestations),
* and the final dispatch result.

All structures are frozen dataclasses that serialize directly to JSON and are
embedded into the SHA-256 hash-chained ledger payload.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, is_dataclass
from typing import Any, Sequence

# ---------------------------------------------------------------------------
# Stable domain constants
# ---------------------------------------------------------------------------

BASELINE_EXP_ID = "control_baseline"
BASELINE_ARM = "control_baseline"
BASELINE_LAYER_ID = "baseline_fallback"

SCHEMA_VERSION = 1
ADJUDICATION_EVENT_KIND = "DISPATCH_ADJUDICATION"

# Per-layer dispositions (the "去向" of every layer in the verdict sheet).
DISPOSITION_KEPT = "KEPT"
DISPOSITION_GUARDRAIL_ROLLBACK = "GUARDRAIL_ROLLBACK"
DISPOSITION_CASCADE_ROLLBACK = "CASCADE_ROLLBACK"
DISPOSITION_COMBO_OOD_ROLLBACK = "COMBO_OOD_ROLLBACK"
DISPOSITION_BASELINE_FALLBACK = "BASELINE_FALLBACK"

DISPOSITION_LABELS: dict[str, str] = {
    DISPOSITION_KEPT: "保留原推荐",
    DISPOSITION_GUARDRAIL_ROLLBACK: "本层护栏越线，回切基线",
    DISPOSITION_CASCADE_ROLLBACK: "安全结论绑定原组合，连带回切基线",
    DISPOSITION_COMBO_OOD_ROLLBACK: "组合级 OOD 拒判，回切基线",
    DISPOSITION_BASELINE_FALLBACK: "无命中层，基线兜底",
}

# Decision status of the whole adjudication sheet.
STATUS_ADOPTED = "ADOPTED"
STATUS_GUARDRAIL_ADJUSTED = "GUARDRAIL_ADJUSTED"
STATUS_CASCADE_ADJUSTED = "CASCADE_ADJUSTED"
STATUS_ALL_BASELINE = "ALL_BASELINE"

# Guardrail check codes (basis evidence codes).
CHECK_LAYER_RISK_SCORE = "LAYER_RISK_SCORE_LIMIT"
CHECK_TIMING_DEVIATION = "TIMING_DEVIATION_LIMIT"
CHECK_LAYER_REWORK_CAP = "LAYER_REWORK_CAP_BREACH"
CHECK_LAYER_REWORK_UPLIFT = "LAYER_REWORK_UPLIFT_EXCEEDED"
CHECK_JOINT_FREE_ENERGY = "JOINT_OOD_HELMHOLTZ_FREE_ENERGY"
CHECK_JOINT_ZNORM = "JOINT_OOD_TELEMETRY_ZNORM"

REASON_RISK_BREACH = "LAYER_RISK_SCORE_EXCEEDED"
REASON_TIMING_BREACH = "LAYER_TIMING_DEVIATION_EXCEEDED"
REASON_REWORK_CAP = "LAYER_REWORK_CAP_BREACHED"
REASON_REWORK_UPLIFT = "LAYER_REWORK_UPLIFT_EXCEEDED"
REASON_CASCADE = "CASCADE_COMBO_SAFETY_INVALIDATED"
REASON_COMBO_OOD = "COMBO_OOD_REJECTED"

# Safety attestation scopes.
SCOPE_ORIGINAL_COMBO_ONLY = "ORIGINAL_COMBO_ONLY"
SCOPE_RECOMPUTABLE = "RECOMPUTABLE"
SCOPE_LAYER_LOCAL = "LAYER_LOCAL"

ATTESTATION_PASS = "PASS"
ATTESTATION_FAIL = "FAIL"
ATTESTATION_INVALIDATED = "INVALIDATED"
ATTESTATION_RECOMPUTED_PASS = "RECOMPUTED_PASS"
ATTESTATION_INTACT = "ORIGINAL_COMBO_INTACT"


@dataclass(frozen=True)
class CascadeBinding:
    """Declares a combination-bound safety conclusion linking several layers.

    A binding says: the safety attestation ``binding_id`` was obtained for the
    exact composition ``layer_ids``.  If one of the present bound layers is
    directly rolled back by its own guardrail, the original conclusion no
    longer certifies the remaining layers.  The adjudicator then decides which
    remaining bound layers must be cascade-rolled-back (or may stay when the
    binding is recomputable and a fresh gate still passes).
    """

    binding_id: str
    layer_ids: tuple[str, ...]
    cascade_targets: str = "bound_remaining"  # bound_remaining | bound_all | explicit | none
    target_layer_ids: tuple[str, ...] = ()
    recompute_after_rollback: bool = False
    reason: str = REASON_CASCADE
    attestation_kind: str = "DECLARED_SAFETY_BINDING"
    enabled: bool = True

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "CascadeBinding":
        def _first(*keys: str, default: Any = ()) -> Any:
            for key in keys:
                if key in raw and raw[key] is not None:
                    return raw[key]
            return default

        layer_raw = _first("layer_ids", "layers", "bound_layers", "depends_on", "dependencies", "layer_id_list")
        target_raw = _first(
            "target_layer_ids",
            "cascade_layer_ids",
            "rollback_layer_ids",
            "cascade_targets_layers",
            "targets",
        )
        return cls(
            binding_id=str(_first("binding_id", "id", "rule_id", "dependency_id", default="cascade_binding")),
            layer_ids=tuple(str(x) for x in layer_raw) if isinstance(layer_raw, (list, tuple)) else (str(layer_raw),),
            cascade_targets=str(_first("cascade_targets", "mode", "scope", "rollback_scope", default="bound_remaining")),
            target_layer_ids=tuple(str(x) for x in target_raw) if isinstance(target_raw, (list, tuple)) else (
                (str(target_raw),) if target_raw != () and target_raw is not None else ()
            ),
            recompute_after_rollback=bool(_first("recompute_after_rollback", "recompute", "reevaluate", default=False)),
            reason=str(_first("reason", "basis", "rationale", default=REASON_CASCADE)),
            attestation_kind=str(_first("attestation_kind", "kind", "safety_kind", default="DECLARED_SAFETY_BINDING")),
            enabled=bool(_first("enabled", "active", default=True)),
        )


@dataclass(frozen=True)
class DispatchAdjudicationPolicy:
    """Thresholds and cascade rules used by the dispatch adjudicator."""

    schema_version: int = SCHEMA_VERSION
    risk_score_limit: float = 0.80
    rate_error_limit_sec_day: float = 6.0
    risk_score_min: float = 0.0
    risk_score_max: float = 1.0
    temperature: float = 1.35
    free_energy_threshold: float = -1.8
    z_norm_threshold: float = 4.2
    max_30d_rework_rate: float = 0.065
    max_relative_uplift: float = 0.02
    min_sample_size: int = 30
    baseline_rate: float = 0.032
    mean_rate_error: float = 1.85
    std_rate_error: float = 1.15
    mean_rework_days: float = 14.2
    std_rework_days: float = 4.5
    composite_risk_rework_weight: float = 0.6
    cascade_bindings: tuple[CascadeBinding, ...] = ()

    @classmethod
    def from_config(
        cls,
        policy_cfg: dict[str, Any],
        guardrail_cfg: dict[str, Any] | None = None,
        calibration_cfg: dict[str, Any] | None = None,
        baseline_cfg: dict[str, Any] | None = None,
    ) -> "DispatchAdjudicationPolicy":
        """Build the policy from ``watch_exp_policy.json`` sections."""
        section = dict(policy_cfg.get("dispatch_adjudication", {}) or {})
        guard = dict(guardrail_cfg or policy_cfg.get("rework_guardrail", {}) or {})
        calib = dict(calibration_cfg or policy_cfg.get("calibration", {}) or {})
        base = dict(baseline_cfg or policy_cfg.get("baseline_stats", {}) or {})
        bindings = tuple(
            CascadeBinding.from_dict(item)
            for item in section.get("cascade_bindings", ())
            if isinstance(item, dict)
        )
        return cls(
            schema_version=int(section.get("schema_version", SCHEMA_VERSION)),
            risk_score_limit=float(section.get("layer_risk_score_limit", 0.80)),
            rate_error_limit_sec_day=float(
                section.get(
                    "rate_error_limit_sec_day",
                    guard.get("rate_error_limit_sec_day", 6.0),
                )
            ),
            risk_score_min=float(section.get("risk_score_min", 0.0)),
            risk_score_max=float(section.get("risk_score_max", 1.0)),
            temperature=float(calib.get("temperature", 1.35)),
            free_energy_threshold=float(calib.get("free_energy_threshold", -1.8)),
            z_norm_threshold=float(calib.get("z_norm_threshold", 4.2)),
            max_30d_rework_rate=float(guard.get("max_30d_rework_rate", 0.065)),
            max_relative_uplift=float(guard.get("max_relative_uplift", 0.02)),
            min_sample_size=int(guard.get("min_sample_size", 30)),
            baseline_rate=float(guard.get("baseline_rate", 0.032)),
            mean_rate_error=float(base.get("mean_rate_error", 1.85)),
            std_rate_error=float(base.get("std_rate_error", 1.15)),
            mean_rework_days=float(base.get("mean_rework_days", 14.2)),
            std_rework_days=float(base.get("std_rework_days", 4.5)),
            composite_risk_rework_weight=float(
                section.get("composite_risk_rework_weight", 0.6)
            ),
            cascade_bindings=bindings,
        )


@dataclass(frozen=True)
class GuardrailCheck:
    """One numeric guardrail comparison forming part of a layer's basis."""

    code: str
    label: str
    signal: str
    value: float
    threshold: float
    breached: bool
    source: str
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LayerGuardrailVerdict:
    """Per-layer risk-score / timing-deviation rework guardrail verdict."""

    layer_id: str
    exp_id: str
    risk_score: float
    risk_score_source: str
    rate_error_sec_day: float
    rate_error_source: str
    checks: tuple[GuardrailCheck, ...]
    breached: bool
    breach_reasons: tuple[str, ...]
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SafetyAttestation:
    """A safety conclusion bound to a (possibly subset of) layer combination."""

    attestation_id: str
    kind: str
    scope: str
    bound_layer_ids: tuple[str, ...]
    bound_exp_ids: tuple[str, ...]
    verdict: str
    decision_basis: str
    checks: tuple[GuardrailCheck, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)
    binding_id: str | None = None
    invalidated_by_layer_ids: tuple[str, ...] = ()
    cascade_layer_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class LayerAdjudication:
    """One row of the verdict sheet: where a layer went and on what basis."""

    ordinal: int
    layer_id: str
    layer_mode: str
    mutex_domain: str
    selected_exp_id: str
    selected_arm: str
    bucket_id: int
    priority_rank: int
    layer_weight: int
    adopted_exp_id: str
    adopted_arm: str
    disposition: str
    disposition_label: str
    destination: str
    rolled_back: bool
    cascade_rolled_back: bool
    guardrail: LayerGuardrailVerdict | None = None
    cascade: dict[str, Any] | None = None
    basis: tuple[dict[str, Any], ...] = ()
    reasons: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class DispatchAdjudication:
    """The complete hash-chain-ready dispatch adjudication sheet (裁决单)."""

    adjudication_id: str
    request_id: str
    dispatcher_id: str
    caliber_code: str
    caliber_family: str
    complication: str
    complication_tier: int
    timestamp_utc: int
    routing_key: str
    config_version: int
    config_hash: str
    original_combo_hash: str
    adopted_combo_hash: str
    decision_status: str
    degraded_store: bool
    layers: tuple[LayerAdjudication, ...]
    adopted_combo: tuple[dict[str, Any], ...]
    final_dispatch: dict[str, Any]
    arbitration_audit: dict[str, Any]
    attestations: tuple[SafetyAttestation, ...]
    cascade_plan: dict[str, Any]
    request_signals: dict[str, Any]
    schema_version: int = SCHEMA_VERSION
    idempotent_replay: bool = False
    ledger_seq: int | None = None
    ledger_entry_id: str | None = None
    entry_hash: str | None = None
    created_at_utc: int = 0


def _jsonable(value: Any) -> Any:
    """Recursively convert dataclasses/tuples to JSON-native dict/list values."""
    if is_dataclass(value) and not isinstance(value, type):
        return _jsonable(asdict(value))
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def adjudication_to_dict(adjudication: DispatchAdjudication) -> dict[str, Any]:
    """Serialize the sheet to a JSON-safe plain dictionary (tuples -> lists)."""
    return _jsonable(asdict(adjudication))


def adopted_combo_from_layers(layers: Sequence[LayerAdjudication]) -> tuple[dict[str, Any], ...]:
    """Build the compact, actually-adopted recommendation combination."""
    combo: list[dict[str, Any]] = []
    for row in layers:
        combo.append(
            {
                "ordinal": row.ordinal,
                "layer_id": row.layer_id,
                "layer_mode": row.layer_mode,
                "mutex_domain": row.mutex_domain,
                "exp_id": row.selected_exp_id,
                "proposed_arm": row.selected_arm,
                "adopted_exp_id": row.adopted_exp_id,
                "adopted_arm": row.adopted_arm,
                "disposition": row.disposition,
                "disposition_label": row.disposition_label,
                "rolled_back": row.rolled_back,
                "cascade_rolled_back": row.cascade_rolled_back,
                "reasons": list(row.reasons),
            }
        )
    return tuple(combo)
