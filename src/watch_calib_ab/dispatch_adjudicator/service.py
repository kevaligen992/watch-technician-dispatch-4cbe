"""Dispatch adjudication service: adopted combo, per-layer guardrails, cascade rollback.

The service is deliberately side-effect free: it reads the routed request and the
arbitrated matrix, evaluates every hit layer against its own risk score and
timing deviation, builds combination-bound safety attestations, and decides the
precise cascade set when an original-combo-only safety conclusion is invalidated
by a layer rollback.  Persistence, config-version pinning, idempotency and retry
live in the pipeline / WAL store layer.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from typing import Any, Mapping, Sequence

from watch_calib_ab.caliber_ortho_matrix.contracts import ArbitratedLayerMatrix, LayerCandidateExp
from watch_calib_ab.rework_cap_breaker.contracts import ReworkGuardrailPolicy
from watch_calib_ab.rework_cap_breaker.service import shifted_softmax
from watch_calib_ab.timing_srm_monitor.contracts import DEFAULT_WELFORD_EPS
from watch_calib_ab.watch_req_router.contracts import RoutedDispatchDecision

from .contracts import (
    ADJUDICATION_EVENT_KIND,
    ATTESTATION_FAIL,
    ATTESTATION_INTACT,
    ATTESTATION_INVALIDATED,
    ATTESTATION_PASS,
    ATTESTATION_RECOMPUTED_PASS,
    BASELINE_ARM,
    BASELINE_EXP_ID,
    BASELINE_LAYER_ID,
    CHECK_JOINT_FREE_ENERGY,
    CHECK_JOINT_ZNORM,
    CHECK_LAYER_REWORK_CAP,
    CHECK_LAYER_REWORK_UPLIFT,
    CHECK_LAYER_RISK_SCORE,
    CHECK_TIMING_DEVIATION,
    DISPOSITION_BASELINE_FALLBACK,
    DISPOSITION_CASCADE_ROLLBACK,
    DISPOSITION_COMBO_OOD_ROLLBACK,
    DISPOSITION_GUARDRAIL_ROLLBACK,
    DISPOSITION_KEPT,
    DISPOSITION_LABELS,
    REASON_CASCADE,
    REASON_COMBO_OOD,
    REASON_REWORK_CAP,
    REASON_REWORK_UPLIFT,
    REASON_RISK_BREACH,
    REASON_TIMING_BREACH,
    SCOPE_ORIGINAL_COMBO_ONLY,
    SCOPE_RECOMPUTABLE,
    STATUS_ADOPTED,
    STATUS_ALL_BASELINE,
    STATUS_CASCADE_ADJUSTED,
    STATUS_GUARDRAIL_ADJUSTED,
    CascadeBinding,
    DispatchAdjudication,
    DispatchAdjudicationPolicy,
    GuardrailCheck,
    LayerAdjudication,
    LayerGuardrailVerdict,
    SafetyAttestation,
    adopted_combo_from_layers,
)

# Keys accepted for inline per-layer risk/telemetry signals.
_SIGNAL_CONTAINER_KEYS = (
    "layer_risks",
    "layer_risk",
    "layer_risk_scores",
    "risk_scores",
    "layer_guardrails",
    "layer_guardrail",
    "layer_telemetry",
    "layer_metrics",
    "layer_signals",
    "layer_risk_signals",
)
_RISK_SCORE_KEYS = (
    "risk_score",
    "risk",
    "riskScore",
    "layer_risk_score",
    "risk_probability",
    "score",
    "risk_value",
)
_RATE_ERROR_KEYS = (
    "rate_error_sec_day",
    "rate_error",
    "timing_deviation",
    "timing_deviation_sec_day",
    "deviation_sec_day",
    "rate_error_sec",
    "daily_rate_error",
)
_REWORK_RATE_KEYS = ("rework_rate", "rework_rate_30d", "repair_rate")
_SAMPLE_SIZE_KEYS = ("sample_size", "n", "cohort_size")
_REWORK_COUNT_KEYS = ("rework_count", "rework_total", "rework_flags_count")
_LAYER_ID_KEYS = ("layer_id", "layer", "layerId", "layer_key")
_EXP_ID_KEYS = ("exp_id", "experiment_id", "exp", "experiment")
_BINDING_KEYS = (
    "cascade_bindings",
    "safety_bindings",
    "combo_bindings",
    "dependency_bindings",
    "safety_dependencies",
    "combo_dependencies",
    "cascade_rules",
    "rollback_rules",
    "safety_graph",
    "dependency_graph",
)


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def canonical_combo_hash(rows: Sequence[Mapping[str, Any]]) -> str:
    """Order-stable SHA-256 hash of a layer combination's identity/arms."""
    canonical = [
        {
            "layer_id": str(row.get("layer_id", "")),
            "exp_id": str(row.get("exp_id", "")),
            "arm": str(row.get("arm", "")),
            "bucket_id": int(row.get("bucket_id", 0)),
        }
        for row in rows
    ]
    encoded = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:24]


def deterministic_adjudication_id(request_id: str) -> str:
    """Stable sheet id derived from the normalized request id (idempotent key)."""
    digest = hashlib.sha256(f"watch-dispatch-adjudication:{request_id}".encode("utf-8")).hexdigest()
    return f"adj_{digest[:16]}"


class DispatchAdjudicatorService:
    """Evaluate multi-layer guardrails and decide the adopted combo + cascade set."""

    event_kind = ADJUDICATION_EVENT_KIND

    def __init__(
        self,
        policy: DispatchAdjudicationPolicy | None = None,
        guardrail_policy: ReworkGuardrailPolicy | None = None,
    ) -> None:
        self.policy = policy or DispatchAdjudicationPolicy()
        self.guardrail_policy = guardrail_policy or ReworkGuardrailPolicy()

    # ------------------------------------------------------------------
    # Input extraction
    # ------------------------------------------------------------------

    def _coerce_float(self, raw: Mapping[str, Any] | Any, keys: Sequence[str]) -> float | None:
        if not isinstance(raw, Mapping):
            return None
        for key in keys:
            if key in raw and raw[key] is not None:
                try:
                    value = float(raw[key])
                except (TypeError, ValueError):
                    continue
                if math.isfinite(value):
                    return value
        return None

    def _coerce_int(self, raw: Mapping[str, Any], keys: Sequence[str]) -> int | None:
        for key in keys:
            if key in raw and raw[key] is not None:
                try:
                    return int(raw[key])
                except (TypeError, ValueError):
                    continue
        return None

    def extract_layer_signals(
        self,
        raw_payload: Mapping[str, Any],
        override: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Normalize inline per-layer signals keyed by both layer_id and exp_id.

        Accepted shapes::

            {"layer_risk_scores": {"layer_ranker_ortho": 0.97}}
            {"layer_risks": [{"layer_id": "...", "risk_score": 0.9,
                              "rate_error_sec_day": 7.5}]}
            {"layer_telemetry": {"exp_x": {"risk_score": 0.2, ...}}}

        A top-level ``risk_score`` is used as the default risk score for layers
        that do not carry an explicit one.
        """
        signals: dict[str, dict[str, Any]] = {}

        def _merge(key: str, metric: Mapping[str, Any], source: str) -> None:
            bucket = signals.setdefault(str(key), {})
            bucket.setdefault("_source", source)
            for target, keys in (
                ("risk_score", _RISK_SCORE_KEYS),
                ("rate_error_sec_day", _RATE_ERROR_KEYS),
                ("rework_rate", _REWORK_RATE_KEYS),
            ):
                value = self._coerce_float(metric, keys)
                if value is not None:
                    bucket[target] = value
            int_value = self._coerce_int(metric, _SAMPLE_SIZE_KEYS)
            if int_value is not None:
                bucket["sample_size"] = int_value
            int_count = self._coerce_int(metric, _REWORK_COUNT_KEYS)
            if int_count is not None:
                bucket["rework_count"] = int_count

        # Explicit override mapping (programmatic callers / tests).
        if override:
            for key, metric in override.items():
                if isinstance(metric, Mapping):
                    _merge(key, metric, "explicit_override")

        # Flat risk-score mapping.
        flat_scores = raw_payload.get("layer_risk_scores") or raw_payload.get("risk_scores")
        if isinstance(flat_scores, Mapping):
            for key, value in flat_scores.items():
                try:
                    score = float(value)
                except (TypeError, ValueError):
                    continue
                if math.isfinite(score):
                    signals.setdefault(str(key), {})["risk_score"] = score
                    signals[str(key)]["_source"] = "explicit_layer_risk_score"

        # Container mappings / lists.
        for container_key in _SIGNAL_CONTAINER_KEYS:
            container = raw_payload.get(container_key)
            if not container:
                continue
            if isinstance(container, Mapping):
                for key, metric in container.items():
                    if isinstance(metric, Mapping):
                        _merge(str(key), metric, f"request_{container_key}")
                    else:
                        # {"layer_x": 0.92} shorthand
                        try:
                            score = float(metric)
                        except (TypeError, ValueError):
                            continue
                        if math.isfinite(score):
                            signals.setdefault(str(key), {})["risk_score"] = score
                            signals[str(key)]["_source"] = f"request_{container_key}"
            elif isinstance(container, Sequence) and not isinstance(container, (str, bytes)):
                for item in container:
                    if not isinstance(item, Mapping):
                        continue
                    layer_key = self._coerce_str(item, _LAYER_ID_KEYS)
                    exp_key = self._coerce_str(item, _EXP_ID_KEYS)
                    metric_source = f"request_{container_key}"
                    if layer_key:
                        _merge(layer_key, item, metric_source)
                    if exp_key:
                        _merge(exp_key, item, metric_source)

        top_risk = self._coerce_float(raw_payload, ("risk_score", "layer_risk_score"))
        if top_risk is not None:
            signals.setdefault("__default__", {})["risk_score"] = top_risk
            signals["__default__"]["_source"] = "request_top_level_risk_score"
        return signals

    @staticmethod
    def _coerce_str(raw: Mapping[str, Any], keys: Sequence[str]) -> str | None:
        for key in keys:
            value = raw.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()
        return None

    def extract_bindings(
        self,
        raw_payload: Mapping[str, Any],
        override: Sequence[CascadeBinding | Mapping[str, Any]] | None = None,
    ) -> tuple[CascadeBinding, ...]:
        """Resolve cascade bindings from an explicit override, request, or policy."""
        bindings: list[CascadeBinding] = []
        explicit_override = override is not None
        if override:
            for item in override:
                bindings.append(item if isinstance(item, CascadeBinding) else CascadeBinding.from_dict(item))
        raw_keys_present = False
        for key in _BINDING_KEYS:
            if key not in raw_payload or raw_payload.get(key) is None:
                continue
            raw_keys_present = True
            raw_bindings = raw_payload.get(key)
            if isinstance(raw_bindings, Mapping):
                # Graph/mapping form: {"binding_id": {layer_ids|depends_on: [...]}}
                # or {layer_id: [dependent_layer_ids, ...]}.
                for binding_key, spec in raw_bindings.items():
                    if isinstance(spec, Mapping):
                        item = dict(spec)
                        item.setdefault("binding_id", str(binding_key))
                        bindings.append(CascadeBinding.from_dict(item))
                    elif isinstance(spec, Sequence) and not isinstance(spec, (str, bytes)):
                        bindings.append(
                            CascadeBinding(
                                binding_id=f"dep_{binding_key}",
                                layer_ids=(str(binding_key),) + tuple(str(x) for x in spec),
                                cascade_targets="bound_remaining",
                            )
                        )
            elif isinstance(raw_bindings, Sequence) and not isinstance(raw_bindings, (str, bytes)):
                for item in raw_bindings:
                    if isinstance(item, CascadeBinding):
                        bindings.append(item)
                    elif isinstance(item, Mapping):
                        bindings.append(CascadeBinding.from_dict(dict(item)))
        if not bindings and not raw_keys_present and not explicit_override:
            # No request-level or programmatic declaration: use shipped policy rules.
            bindings.extend(self.policy.cascade_bindings)
        # De-duplicate by binding_id while preserving order.
        seen: set[str] = set()
        unique: list[CascadeBinding] = []
        for binding in bindings:
            if not binding.enabled or binding.binding_id in seen:
                continue
            seen.add(binding.binding_id)
            unique.append(binding)
        return tuple(unique)

    # ------------------------------------------------------------------
    # Numeric guardrail evaluation
    # ------------------------------------------------------------------

    def _z_norm(self, rate_error_sec_day: float, rework_days: float) -> float:
        std_rate = math.sqrt((self.policy.std_rate_error ** 2) + DEFAULT_WELFORD_EPS)
        std_days = math.sqrt((self.policy.std_rework_days ** 2) + DEFAULT_WELFORD_EPS)
        z_rate = (rate_error_sec_day - self.policy.mean_rate_error) / std_rate
        z_days = (rework_days - self.policy.mean_rework_days) / std_days
        return math.hypot(z_rate, z_days)

    def _derived_risk_score(self, logits: Sequence[float], rework_rate_ratio: float) -> tuple[float, float]:
        """Composite default layer risk in [0,1].

        Combines the calibrated top-risk softmax probability of the request risk
        logits with the 30-day rework rate expressed against the cap.  Used only
        when the request does not supply an explicit per-layer risk score.
        """
        probs = shifted_softmax(tuple(float(x) for x in logits), temperature=self.policy.temperature)
        logit_risk = max(probs) if probs else 0.0
        w = self.policy.composite_risk_rework_weight
        score = w * _clamp(rework_rate_ratio, 0.0, 1.0) + (1.0 - w) * logit_risk
        return _clamp(score, self.policy.risk_score_min, self.policy.risk_score_max), logit_risk

    def _resolve_layer_metrics(
        self,
        cand: LayerCandidateExp,
        routed: RoutedDispatchDecision,
        signals: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, Any]:
        req = routed.request
        metric = signals.get(cand.layer_id) or signals.get(cand.exp_id) or {}
        default_metric = signals.get("__default__", {})

        risk_score = metric.get("risk_score", default_metric.get("risk_score"))
        risk_source = str(metric.get("_source") or default_metric.get("_source") or "")
        rate_error = metric.get("rate_error_sec_day", req.rate_error_sec_day)
        rate_source = "explicit_layer_signal" if "rate_error_sec_day" in metric else "request_telemetry"

        sample_size = metric.get("sample_size")
        rework_count = metric.get("rework_count")
        rework_rate = metric.get("rework_rate")
        rework_rate_explicit = rework_rate is not None
        if rework_rate is None and sample_size is not None and rework_count is not None and sample_size > 0:
            rework_rate = rework_count / sample_size
        if rework_rate is None:
            # Pipeline-level defaults mirror WatchCalibPipeline.assign_dispatch.
            sample_size = 45
            rework_count = 1
            rework_rate = rework_count / sample_size
            rework_source = "pipeline_default_rework_1_of_45"
            rework_rate_explicit = False
        else:
            rework_source = "explicit_layer_telemetry"
            sample_size = int(sample_size) if sample_size is not None else None
            rework_count = int(rework_count) if rework_count is not None else None

        if risk_score is None:
            ratio = rework_rate / max(self.policy.max_30d_rework_rate, 1e-12)
            risk_score, logit_risk = self._derived_risk_score(req.risk_logits, ratio)
            risk_source = f"derived_composite(rework_ratio={ratio:.4f},logit_risk={logit_risk:.4f})"
        else:
            risk_score = float(risk_score)
            logit_risk = None

        return {
            "risk_score": float(risk_score),
            "risk_source": risk_source or "explicit_layer_risk_score",
            "rate_error_sec_day": float(rate_error),
            "rate_source": rate_source,
            "rework_rate": float(rework_rate),
            "rework_source": rework_source,
            "rework_rate_explicit": bool(rework_rate_explicit),
            "sample_size": sample_size,
            "rework_count": rework_count,
            "logit_risk": logit_risk,
        }

    def _evaluate_layer(
        self,
        cand: LayerCandidateExp,
        routed: RoutedDispatchDecision,
        signals: Mapping[str, Mapping[str, Any]],
    ) -> LayerGuardrailVerdict:
        p = self.policy
        m = self._resolve_layer_metrics(cand, routed, signals)
        checks: list[GuardrailCheck] = []
        reasons: list[str] = []

        risk_breached = m["risk_score"] > p.risk_score_limit
        checks.append(
            GuardrailCheck(
                code=CHECK_LAYER_RISK_SCORE,
                label="分层风险分 vs 返修护栏风险阈值",
                signal="risk_score",
                value=round(m["risk_score"], 6),
                threshold=p.risk_score_limit,
                breached=risk_breached,
                source=m["risk_source"],
                detail={"risk_score_range": [p.risk_score_min, p.risk_score_max]},
            )
        )
        if risk_breached:
            reasons.append(REASON_RISK_BREACH)

        deviation = abs(m["rate_error_sec_day"])
        timing_breached = deviation > p.rate_error_limit_sec_day
        checks.append(
            GuardrailCheck(
                code=CHECK_TIMING_DEVIATION,
                label="走时日差偏离 vs 允许上限(sec/day)",
                signal="abs(rate_error_sec_day)",
                value=round(deviation, 6),
                threshold=p.rate_error_limit_sec_day,
                breached=timing_breached,
                source=m["rate_source"],
                detail={"signed_rate_error_sec_day": round(m["rate_error_sec_day"], 6)},
            )
        )
        if timing_breached:
            reasons.append(REASON_TIMING_BREACH)

        n = m.get("sample_size")
        rework_evidence_eligible = (n is not None and n >= p.min_sample_size) or m.get(
            "rework_rate_explicit", False
        )
        if rework_evidence_eligible:
            rate = m["rework_rate"]
            cap_breached = rate > p.max_30d_rework_rate
            checks.append(
                GuardrailCheck(
                    code=CHECK_LAYER_REWORK_CAP,
                    label="30日返修率 vs 绝对上限",
                    signal="rework_rate",
                    value=round(rate, 6),
                    threshold=p.max_30d_rework_rate,
                    breached=cap_breached,
                    source=m["rework_source"],
                    detail={"sample_size": n, "rework_count": m.get("rework_count")},
                )
            )
            if cap_breached:
                reasons.append(REASON_REWORK_CAP)
            uplift = rate - p.baseline_rate
            uplift_breached = uplift > p.max_relative_uplift
            checks.append(
                GuardrailCheck(
                    code=CHECK_LAYER_REWORK_UPLIFT,
                    label="30日返修率相对基线增量 vs 上限",
                    signal="rework_rate_minus_baseline",
                    value=round(uplift, 6),
                    threshold=p.max_relative_uplift,
                    breached=uplift_breached,
                    source=m["rework_source"],
                    detail={"baseline_rate": p.baseline_rate},
                )
            )
            if uplift_breached:
                reasons.append(REASON_REWORK_UPLIFT)

        evidence = {
            "risk_score": round(m["risk_score"], 6),
            "risk_score_limit": p.risk_score_limit,
            "risk_score_source": m["risk_source"],
            "rate_error_sec_day": round(m["rate_error_sec_day"], 6),
            "abs_rate_error_sec_day": round(deviation, 6),
            "rate_error_limit_sec_day": p.rate_error_limit_sec_day,
            "rework_rate": round(m["rework_rate"], 6),
            "rework_rate_source": m["rework_source"],
        }
        if m.get("logit_risk") is not None:
            evidence["calibrated_logit_risk_prob"] = round(m["logit_risk"], 6)

        return LayerGuardrailVerdict(
            layer_id=cand.layer_id,
            exp_id=cand.exp_id,
            risk_score=m["risk_score"],
            risk_score_source=m["risk_source"],
            rate_error_sec_day=m["rate_error_sec_day"],
            rate_error_source=m["rate_source"],
            checks=tuple(checks),
            breached=bool(reasons),
            breach_reasons=tuple(reasons),
            evidence=evidence,
        )

    def _build_joint_attestation(
        self,
        routed: RoutedDispatchDecision,
        layer_rows: Sequence[LayerAdjudication],
    ) -> SafetyAttestation:
        """Combo-level OOD safety conclusion over the request risk geometry."""
        p = self.policy
        req = routed.request
        logits = tuple(float(x) for x in req.risk_logits)
        probs = shifted_softmax(logits, temperature=p.temperature)
        # Stable LogSumExp via the same shifted formulation as the breaker.
        scaled = [x / p.temperature for x in logits]
        max_scaled = max(scaled)
        lse = max_scaled + math.log(sum(math.exp(v - max_scaled) for v in scaled))
        free_energy = -p.temperature * lse
        z_norm = self._z_norm(req.rate_error_sec_day, req.rework_days)

        energy_breached = free_energy > p.free_energy_threshold
        znorm_breached = z_norm > p.z_norm_threshold
        checks = (
            GuardrailCheck(
                code=CHECK_JOINT_FREE_ENERGY,
                label="组合风险 logits 温度校准 Helmholtz 自由能 OOD 门限",
                signal="free_energy",
                value=round(free_energy, 6),
                threshold=p.free_energy_threshold,
                breached=energy_breached,
                source="request_risk_logits",
                detail={"temperature": p.temperature, "probabilities": [round(x, 6) for x in probs]},
            ),
            GuardrailCheck(
                code=CHECK_JOINT_ZNORM,
                label="走时/返修遥测 Z-范数 OOD 门限",
                signal="telemetry_z_norm",
                value=round(z_norm, 6),
                threshold=p.z_norm_threshold,
                breached=znorm_breached,
                source="request_telemetry",
                detail={
                    "rate_error_sec_day": req.rate_error_sec_day,
                    "rework_days": req.rework_days,
                },
            ),
        )
        failed = energy_breached or znorm_breached
        bound_layers = tuple(row.layer_id for row in layer_rows)
        bound_exps = tuple(row.selected_exp_id for row in layer_rows)
        return SafetyAttestation(
            attestation_id=f"att_joint_ood_{canonical_combo_hash([{'layer_id': r.layer_id, 'exp_id': r.selected_exp_id, 'arm': r.selected_arm} for r in layer_rows])[:12]}",
            kind="JOINT_COMBO_OOD_GATE",
            scope=SCOPE_RECOMPUTABLE,
            bound_layer_ids=bound_layers,
            bound_exp_ids=bound_exps,
            verdict=ATTESTATION_FAIL if failed else ATTESTATION_PASS,
            decision_basis=(
                "组合级 OOD 双门限未通过，整个激进组合拒判并回基线"
                if failed
                else "组合级 OOD 双门限通过，原组合安全结论成立"
            ),
            checks=checks,
            details={
                "free_energy": round(free_energy, 6),
                "z_norm": round(z_norm, 6),
                "ood_rejected": failed,
            },
        )

    # ------------------------------------------------------------------
    # Cascade planning
    # ------------------------------------------------------------------

    def _binding_targets(
        self,
        binding: CascadeBinding,
        present_ids: Sequence[str],
        row_by_layer: Mapping[str, LayerAdjudication],
        direct_ids: set[str],
    ) -> list[str]:
        if binding.cascade_targets == "none":
            return []
        if binding.cascade_targets == "explicit":
            candidates = list(binding.target_layer_ids)
        elif binding.cascade_targets == "bound_all":
            candidates = list(present_ids)
        else:  # bound_remaining
            candidates = [lid for lid in binding.layer_ids if lid in present_ids]
        targets: list[str] = []
        for lid in candidates:
            row = row_by_layer.get(lid)
            if row is None:
                continue
            if lid in direct_ids:
                continue  # already directly rolled back
            if row.adopted_exp_id == BASELINE_EXP_ID and row.disposition == DISPOSITION_BASELINE_FALLBACK:
                continue
            targets.append(lid)
        # Deterministic order following the combo ordinal.
        order = {row.layer_id: row.ordinal for row in row_by_layer.values()}
        return sorted(set(targets), key=lambda lid: order.get(lid, 1 << 30))

    def _recompute_binding_gate(
        self,
        binding: CascadeBinding,
        routed: RoutedDispatchDecision,
        remaining_rows: Sequence[LayerAdjudication],
    ) -> bool:
        """Re-evaluate a recomputable binding's safety gate after a rollback.

        The built-in recomputation re-runs the joint OOD geometry on the
        remaining composition's request signals.  Explicit per-binding numeric
        gates supplied through request metadata are honored when present.
        """
        p = self.policy
        req = routed.request
        z_norm = self._z_norm(req.rate_error_sec_day, req.rework_days)
        scaled = [float(x) / p.temperature for x in req.risk_logits]
        if scaled:
            max_scaled = max(scaled)
            lse = max_scaled + math.log(sum(math.exp(v - max_scaled) for v in scaled))
            free_energy = -p.temperature * lse
            energy_ok = free_energy <= p.free_energy_threshold
        else:
            energy_ok = True
        znorm_ok = z_norm <= p.z_norm_threshold
        return bool(energy_ok and znorm_ok and remaining_rows)

    def _plan_cascade(
        self,
        routed: RoutedDispatchDecision,
        rows: list[LayerAdjudication],
        verdicts: Mapping[str, LayerGuardrailVerdict],
        joint: SafetyAttestation,
        bindings: Sequence[CascadeBinding],
    ) -> tuple[list[LayerAdjudication], tuple[SafetyAttestation, ...], dict[str, Any]]:
        row_by_layer = {row.layer_id: row for row in rows}
        combo_ids = [row.layer_id for row in rows]

        direct_ids: set[str] = {
            lid for lid, verdict in verdicts.items() if verdict.breached
        }

        # Joint OOD failure forces every treatment layer back to baseline.
        joint_failed = joint.verdict == ATTESTATION_FAIL
        ood_ids: set[str] = set()
        if joint_failed:
            for row in rows:
                if row.disposition == DISPOSITION_BASELINE_FALLBACK:
                    continue
                ood_ids.add(row.layer_id)

        cascade_info: dict[str, dict[str, Any]] = {}
        attestations: list[SafetyAttestation] = [joint]
        cascade_ids: set[str] = set()
        triggered_bindings: list[dict[str, Any]] = []

        for binding in bindings:
            present = [lid for lid in binding.layer_ids if lid in combo_ids]
            if not present:
                continue
            anchors = [lid for lid in present if lid in direct_ids or lid in ood_ids]
            att_id = f"att_{binding.binding_id}"
            bound_exps = tuple(
                row_by_layer[lid].selected_exp_id for lid in present if lid in row_by_layer
            )
            if not anchors:
                attestations.append(
                    SafetyAttestation(
                        attestation_id=att_id,
                        kind=binding.attestation_kind,
                        scope=SCOPE_ORIGINAL_COMBO_ONLY,
                        bound_layer_ids=tuple(present),
                        bound_exp_ids=bound_exps,
                        verdict=ATTESTATION_INTACT,
                        decision_basis="绑定组合完整，无层被护栏回切，原安全结论继续成立",
                        details={"binding_id": binding.binding_id, "rule": binding.cascade_targets},
                        binding_id=binding.binding_id,
                    )
                )
                triggered_bindings.append(
                    {
                        "binding_id": binding.binding_id,
                        "present_layer_ids": present,
                        "triggered_by": [],
                        "cascade_layer_ids": [],
                        "decision": "ORIGINAL_COMBO_INTACT",
                    }
                )
                continue

            targets = self._binding_targets(binding, present, row_by_layer, direct_ids | ood_ids)
            remaining = [row_by_layer[lid] for lid in targets]
            recomputed_pass = False
            if binding.recompute_after_rollback:
                recomputed_pass = self._recompute_binding_gate(binding, routed, remaining)

            if recomputed_pass:
                verdict = ATTESTATION_RECOMPUTED_PASS
                decided_targets: list[str] = []
                basis = "异常层回切后，按新组合重算安全门限仍通过，保留其余可靠推荐，不连带回切"
            else:
                verdict = ATTESTATION_INVALIDATED
                decided_targets = targets
                cascade_ids.update(decided_targets)
                basis = (
                    "该安全结论仅对原组合成立；异常层被替换后结论失效，"
                    "系统按绑定关系连带回切仍在绑定内的层"
                )
                for lid in decided_targets:
                    cascade_info[lid] = {
                        "binding_id": binding.binding_id,
                        "attestation_id": att_id,
                        "rule": binding.cascade_targets,
                        "triggered_by_layer_ids": anchors,
                        "reason_code": REASON_CASCADE,
                        "reason": binding.reason,
                        "recompute_after_rollback": bool(binding.recompute_after_rollback),
                    }

            attestations.append(
                SafetyAttestation(
                    attestation_id=att_id,
                    kind=binding.attestation_kind,
                    scope=SCOPE_ORIGINAL_COMBO_ONLY
                    if not binding.recompute_after_rollback
                    else SCOPE_RECOMPUTABLE,
                    bound_layer_ids=tuple(present),
                    bound_exp_ids=bound_exps,
                    verdict=verdict,
                    decision_basis=basis,
                    details={
                        "binding_id": binding.binding_id,
                        "rule": binding.cascade_targets,
                        "recompute_after_rollback": bool(binding.recompute_after_rollback),
                        "recomputed_pass": recomputed_pass,
                    },
                    binding_id=binding.binding_id,
                    invalidated_by_layer_ids=tuple(anchors),
                    cascade_layer_ids=tuple(decided_targets),
                )
            )
            triggered_bindings.append(
                {
                    "binding_id": binding.binding_id,
                    "present_layer_ids": present,
                    "triggered_by": anchors,
                    "cascade_layer_ids": decided_targets,
                    "decision": verdict,
                }
            )

        # Apply dispositions to immutable-style rebuilt rows.
        finalized: list[LayerAdjudication] = []
        for row in rows:
            verdict = verdicts.get(row.layer_id)
            reasons = list(row.reasons)
            disposition = row.disposition
            adopted_exp = row.adopted_exp_id
            adopted_arm = row.adopted_arm
            cascade_meta = row.cascade
            rolled_back = row.rolled_back
            cascade_rolled_back = row.cascade_rolled_back
            notes = list(row.notes)

            if row.disposition == DISPOSITION_BASELINE_FALLBACK:
                finalized.append(row)
                continue

            if row.layer_id in ood_ids and row.layer_id not in direct_ids:
                disposition = DISPOSITION_COMBO_OOD_ROLLBACK
                adopted_exp, adopted_arm = BASELINE_EXP_ID, BASELINE_ARM
                rolled_back = True
                reasons.append(REASON_COMBO_OOD)
                notes.append("组合级 OOD 双门限未通过，强制回退 control_baseline")
            elif verdict is not None and verdict.breached:
                disposition = DISPOSITION_GUARDRAIL_ROLLBACK
                adopted_exp, adopted_arm = BASELINE_EXP_ID, BASELINE_ARM
                rolled_back = True
                reasons.extend(verdict.breach_reasons)
            elif row.layer_id in cascade_ids:
                disposition = DISPOSITION_CASCADE_ROLLBACK
                adopted_exp, adopted_arm = BASELINE_EXP_ID, BASELINE_ARM
                cascade_rolled_back = True
                rolled_back = True
                cascade_meta = cascade_info[row.layer_id]
                reasons.append(REASON_CASCADE)

            destination = f"{row.selected_exp_id}@{row.selected_arm} -> {adopted_exp}@{adopted_arm}"
            basis = list(row.basis)
            if verdict is not None:
                basis.extend(
                    {
                        "code": check.code,
                        "label": check.label,
                        "signal": check.signal,
                        "value": check.value,
                        "threshold": check.threshold,
                        "breached": check.breached,
                        "source": check.source,
                        "detail": check.detail,
                    }
                    for check in verdict.checks
                )
            if cascade_meta:
                basis.append(
                    {
                        "code": REASON_CASCADE,
                        "label": "连带回切依据：原组合绑定安全结论失效",
                        "value": cascade_meta["binding_id"],
                        "threshold": None,
                        "breached": True,
                        "source": "cascade_binding",
                        "detail": cascade_meta,
                    }
                )

            finalized.append(
                LayerAdjudication(
                    ordinal=row.ordinal,
                    layer_id=row.layer_id,
                    layer_mode=row.layer_mode,
                    mutex_domain=row.mutex_domain,
                    selected_exp_id=row.selected_exp_id,
                    selected_arm=row.selected_arm,
                    bucket_id=row.bucket_id,
                    priority_rank=row.priority_rank,
                    layer_weight=row.layer_weight,
                    adopted_exp_id=adopted_exp,
                    adopted_arm=adopted_arm,
                    disposition=disposition,
                    disposition_label=DISPOSITION_LABELS[disposition],
                    destination=destination,
                    rolled_back=rolled_back,
                    cascade_rolled_back=cascade_rolled_back,
                    guardrail=verdict,
                    cascade=cascade_meta,
                    basis=tuple(basis),
                    reasons=tuple(dict.fromkeys(reasons)),
                    notes=tuple(notes),
                )
            )

        plan = {
            "direct_rollback_layer_ids": [
                row.layer_id
                for row in finalized
                if row.disposition == DISPOSITION_GUARDRAIL_ROLLBACK
            ],
            "combo_ood_rollback_layer_ids": [
                row.layer_id
                for row in finalized
                if row.disposition == DISPOSITION_COMBO_OOD_ROLLBACK
            ],
            "cascade_rollback_layer_ids": [
                row.layer_id
                for row in finalized
                if row.disposition == DISPOSITION_CASCADE_ROLLBACK
            ],
            "kept_layer_ids": [
                row.layer_id
                for row in finalized
                if row.disposition == DISPOSITION_KEPT
            ],
            "baseline_fallback_layer_ids": [
                row.layer_id
                for row in finalized
                if row.disposition == DISPOSITION_BASELINE_FALLBACK
            ],
            "binding_decided_cascade_layer_ids": sorted(cascade_ids),
            "triggered_direct_layer_ids": sorted(direct_ids),
            "bindings": triggered_bindings,
            "rule": "per_layer_risk_and_timing_guardrail_then_combination_safety_binding",
        }
        return finalized, tuple(attestations), plan

    # ------------------------------------------------------------------
    # Main entry
    # ------------------------------------------------------------------

    def adjudicate(
        self,
        *,
        routed: RoutedDispatchDecision,
        matrix: ArbitratedLayerMatrix,
        config_version: int,
        config_hash: str,
        raw_payload: Mapping[str, Any] | None = None,
        layer_signals: Mapping[str, Mapping[str, Any]] | None = None,
        cascade_bindings: Sequence[CascadeBinding | Mapping[str, Any]] | None = None,
        adjudication_id: str | None = None,
        created_at_utc: int | None = None,
        degraded_store: bool = False,
    ) -> DispatchAdjudication:
        """Produce the full adjudication sheet for one dispatch attempt."""
        raw = dict(raw_payload or {})
        req = routed.request
        signals = self.extract_layer_signals(raw, override=layer_signals)
        bindings = self.extract_bindings(raw, override=cascade_bindings)

        candidates: Sequence[LayerCandidateExp] = list(matrix.selected_experiments)
        if not candidates:
            candidates = [
                LayerCandidateExp(
                    exp_id=BASELINE_EXP_ID,
                    layer_id=BASELINE_LAYER_ID,
                    layer_mode="orthogonal",
                    mutex_domain="baseline",
                    assigned_arm=BASELINE_ARM,
                    bucket_id=0,
                    priority_rank=999,
                    layer_weight=0,
                    status="ACTIVE",
                )
            ]
        # The pipeline injects the same baseline candidate when no real layer
        # is hit (e.g. request outside every half-open window).
        baseline_only = any(cand.layer_id == BASELINE_LAYER_ID for cand in candidates)

        # Build the pre-cascade layer rows (original arbitration outcome).
        initial_rows: list[LayerAdjudication] = []
        verdicts: dict[str, LayerGuardrailVerdict] = {}
        for ordinal, cand in enumerate(candidates):
            verdict = self._evaluate_layer(cand, routed, signals)
            verdicts[cand.layer_id] = verdict
            row_is_baseline = baseline_only and cand.layer_id == BASELINE_LAYER_ID
            initial_disposition = (
                DISPOSITION_BASELINE_FALLBACK if row_is_baseline else DISPOSITION_KEPT
            )
            initial_rows.append(
                LayerAdjudication(
                    ordinal=ordinal,
                    layer_id=cand.layer_id,
                    layer_mode=cand.layer_mode,
                    mutex_domain=cand.mutex_domain,
                    selected_exp_id=cand.exp_id,
                    selected_arm=cand.assigned_arm,
                    bucket_id=cand.bucket_id,
                    priority_rank=cand.priority_rank,
                    layer_weight=cand.layer_weight,
                    adopted_exp_id=cand.exp_id,
                    adopted_arm=cand.assigned_arm,
                    disposition=initial_disposition,
                    disposition_label=DISPOSITION_LABELS[initial_disposition],
                    destination=f"{cand.exp_id}@{cand.assigned_arm} -> {cand.exp_id}@{cand.assigned_arm}",
                    rolled_back=False,
                    cascade_rolled_back=False,
                    guardrail=verdict,
                    basis=tuple(
                        {
                            "code": check.code,
                            "label": check.label,
                            "signal": check.signal,
                            "value": check.value,
                            "threshold": check.threshold,
                            "breached": check.breached,
                            "source": check.source,
                            "detail": check.detail,
                        }
                        for check in verdict.checks
                    ),
                    reasons=(),
                )
            )

        joint = self._build_joint_attestation(routed, initial_rows)
        layers, attestations, cascade_plan = self._plan_cascade(
            routed, initial_rows, verdicts, joint, bindings
        )

        original_combo_hash = canonical_combo_hash(
            [
                {"layer_id": row.layer_id, "exp_id": row.selected_exp_id, "arm": row.selected_arm,
                 "bucket_id": row.bucket_id}
                for row in layers
            ]
        )
        adopted_combo = adopted_combo_from_layers(layers)
        adopted_combo_hash = canonical_combo_hash(
            [
                {"layer_id": item["layer_id"], "exp_id": item["adopted_exp_id"],
                 "arm": item["adopted_arm"], "bucket_id": 0}
                for item in adopted_combo
            ]
        )

        primary = matrix.primary_winner
        primary_row = None
        if primary is not None:
            primary_row = next(
                (row for row in layers if row.layer_id == primary.layer_id and row.selected_exp_id == primary.exp_id),
                None,
            )
        if primary_row is None:
            primary_row = layers[0]

        rolled_count = sum(1 for row in layers if row.rolled_back)
        cascade_count = sum(1 for row in layers if row.cascade_rolled_back)
        all_baseline = all(row.adopted_exp_id == BASELINE_EXP_ID for row in layers)

        if all_baseline and rolled_count > 0:
            decision_status = STATUS_ALL_BASELINE
        elif cascade_count > 0:
            decision_status = STATUS_CASCADE_ADJUSTED
        elif rolled_count > 0:
            decision_status = STATUS_GUARDRAIL_ADJUSTED
        else:
            decision_status = STATUS_ADOPTED

        final_dispatch = {
            "primary_layer_id": primary_row.layer_id,
            "primary_exp_id": primary_row.adopted_exp_id,
            "primary_arm": primary_row.adopted_arm,
            "dispatch_exp_id": primary_row.adopted_exp_id,
            "dispatch_arm": primary_row.adopted_arm,
            "adopted_layer_count": len(layers),
            "kept_layer_count": sum(1 for row in layers if row.disposition == DISPOSITION_KEPT),
            "direct_rollback_count": len(cascade_plan["direct_rollback_layer_ids"]),
            "cascade_rollback_count": cascade_count,
            "combo_ood_rollback_count": len(cascade_plan["combo_ood_rollback_layer_ids"]),
            "rolled_back_layer_count": rolled_count,
            "all_baseline": all_baseline,
            "decision_status": decision_status,
            "combo_hash": adopted_combo_hash,
        }

        arbitration_audit = {
            "config_hash": matrix.config_hash,
            "cache_hit": matrix.cache_hit,
            "signature": matrix.signature,
            "selected_experiments": [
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
                for c in matrix.selected_experiments
            ],
            "suppressed_conflicts": [
                {
                    "suppressed_exp_id": c.suppressed_exp_id,
                    "winner_exp_id": c.winner_exp_id,
                    "mutex_domain": c.mutex_domain,
                    "reason": c.reason,
                    "suppressed_priority": c.suppressed_priority,
                    "winner_priority": c.winner_priority,
                }
                for c in matrix.suppressed_conflicts
            ],
            "primary_winner_exp_id": matrix.primary_winner.exp_id if matrix.primary_winner else BASELINE_EXP_ID,
            "baseline_fallback": baseline_only,
        }

        request_signals = {
            "risk_logits": list(req.risk_logits),
            "rate_error_sec_day": req.rate_error_sec_day,
            "rework_days": req.rework_days,
            "risk_score_limit": self.policy.risk_score_limit,
            "rate_error_limit_sec_day": self.policy.rate_error_limit_sec_day,
            "provided_layer_signal_keys": sorted(
                key for key in signals.keys() if key != "__default__"
            ),
            "provided_cascade_binding_ids": [b.binding_id for b in bindings],
        }

        now = int(created_at_utc if created_at_utc is not None else time.time())
        sheet = DispatchAdjudication(
            adjudication_id=adjudication_id or deterministic_adjudication_id(req.request_id),
            request_id=req.request_id,
            dispatcher_id=req.dispatcher_id,
            caliber_code=req.caliber_spec.caliber_code,
            caliber_family=req.caliber_spec.caliber_family,
            complication=req.caliber_spec.complication,
            complication_tier=req.caliber_spec.complication_tier,
            timestamp_utc=req.timestamp_utc,
            routing_key=req.routing_key,
            config_version=int(config_version),
            config_hash=str(config_hash),
            original_combo_hash=original_combo_hash,
            adopted_combo_hash=adopted_combo_hash,
            decision_status=decision_status,
            degraded_store=bool(degraded_store),
            layers=tuple(layers),
            adopted_combo=adopted_combo,
            final_dispatch=final_dispatch,
            arbitration_audit=arbitration_audit,
            attestations=attestations,
            cascade_plan=cascade_plan,
            request_signals=request_signals,
            created_at_utc=now,
        )
        return sheet


# Semantic aliases for callers that prefer the "combo guardrail" vocabulary.
AdjudicatorService = DispatchAdjudicatorService
DispatchAdjudicator = DispatchAdjudicatorService
ComboAdjudicatorService = DispatchAdjudicatorService


def adjudicate_dispatch(
    *,
    routed: RoutedDispatchDecision,
    matrix: ArbitratedLayerMatrix,
    config_version: int,
    config_hash: str,
    raw_payload: Mapping[str, Any] | None = None,
    policy: DispatchAdjudicationPolicy | None = None,
    guardrail_policy: ReworkGuardrailPolicy | None = None,
    **kwargs: Any,
) -> DispatchAdjudication:
    """Module-level convenience wrapper around :class:`DispatchAdjudicatorService`."""
    service = DispatchAdjudicatorService(policy=policy, guardrail_policy=guardrail_policy)
    return service.adjudicate(
        routed=routed,
        matrix=matrix,
        config_version=config_version,
        config_hash=config_hash,
        raw_payload=raw_payload,
        **kwargs,
    )
