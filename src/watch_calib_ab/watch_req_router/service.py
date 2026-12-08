"""Deterministic SHA-256 salted bucketing, caliber parsing, and half-open window routing."""

from __future__ import annotations

import hashlib
import math
from typing import Any, Sequence

from .contracts import (
    CALIBER_CODE_RE,
    COMPLICATION_TIERS,
    DEFAULT_TOTAL_BUCKETS,
    DispatchRouteRequest,
    ExperimentFlightWindow,
    LayerBucketSlot,
    NormalizedCaliberSpec,
    RoutedDispatchDecision,
    WindowOverlapWarning,
    is_within_half_open,
    normalize_horology_text,
    parse_utc_epoch,
)


def parse_caliber_spec(
    raw_caliber: str,
    complication: str,
    target_cosc_sec_day: float = 4.0,
) -> NormalizedCaliberSpec:
    """Clean raw caliber text and derive complication tier and COSC precision grade."""
    cleaned_caliber = normalize_horology_text(raw_caliber)
    if not cleaned_caliber:
        raise ValueError("caliber_raw cannot be empty after normalization")

    comp_clean = normalize_horology_text(complication).lower().replace(" ", "_")
    if comp_clean not in COMPLICATION_TIERS:
        if "tourbillon" in cleaned_caliber.lower():
            comp_clean = "tourbillon"
        elif "chrono" in cleaned_caliber.lower() or "7750" in cleaned_caliber:
            comp_clean = "chronograph"
        elif "gmt" in cleaned_caliber.lower():
            comp_clean = "gmt"
        else:
            comp_clean = "three_hand_date"

    match = CALIBER_CODE_RE.search(cleaned_caliber)
    if match:
        caliber_code = match.group(1).upper()
    else:
        tokens = [tok for tok in cleaned_caliber.upper().replace("/", " ").split() if len(tok) >= 2]
        caliber_code = tokens[0] if tokens else "UNKNOWN"

    upper_full = cleaned_caliber.upper()
    if "ETA" in upper_full or "2824" in upper_full or "2892" in upper_full:
        family = "ETA_WORKHORSE"
    elif "7750" in upper_full or "VALJOUX" in upper_full:
        family = "VALJOUX_CHRONO"
    elif "3235" in upper_full or "3135" in upper_full:
        family = "INHOUSE_COAX_ROTOR"
    elif "89" in upper_full or COMPLICATION_TIERS[comp_clean] >= 5:
        family = "GRAND_COMPLICATION"
    else:
        family = "STANDARD_MECHANICAL"

    if target_cosc_sec_day <= 1.5:
        grade = "OBSERVATORY"
    elif target_cosc_sec_day <= 4.0:
        grade = "COSC"
    else:
        grade = "STANDARD"

    return NormalizedCaliberSpec(
        raw_caliber=cleaned_caliber,
        caliber_code=caliber_code,
        caliber_family=family,
        complication=comp_clean,
        complication_tier=COMPLICATION_TIERS[comp_clean],
        precision_grade=grade,
        target_cosc_sec_day=float(target_cosc_sec_day),
    )


def salted_sha256_bucket(
    layer_salt: str,
    routing_key: str,
    total_buckets: int = DEFAULT_TOTAL_BUCKETS,
) -> int:
    """Map (layer_salt, routing_key) deterministically into [0, total_buckets)."""
    if total_buckets <= 0:
        raise ValueError("total_buckets must be positive")
    digest = hashlib.sha256(f"{layer_salt}:{routing_key}".encode("utf-8")).digest()
    bucket_int = int.from_bytes(digest[:8], byteorder="big", signed=False)
    return bucket_int % total_buckets


def pick_arm_for_bucket(
    bucket_id: int,
    traffic_ratio: dict[str, float],
    total_buckets: int = DEFAULT_TOTAL_BUCKETS,
) -> str:
    """Assign an experiment arm proportionally across deterministic bucket intervals."""
    if not traffic_ratio:
        return "control_baseline"
    ordered_arms = sorted((str(arm), max(0.0, float(weight))) for arm, weight in traffic_ratio.items())
    total_weight = sum(weight for _, weight in ordered_arms)
    if total_weight <= 0.0:
        return "control_baseline"
    cumulative = 0.0
    threshold = (bucket_id + 0.5) / float(total_buckets)
    for arm, weight in ordered_arms:
        cumulative += weight / total_weight
        if threshold <= cumulative:
            return arm
    return ordered_arms[-1][0]


def detect_window_overlaps(
    windows: Sequence[ExperimentFlightWindow],
) -> list[WindowOverlapWarning]:
    """Detect all pairwise overlapping half-open windows within the same mutex domain."""
    warnings: list[WindowOverlapWarning] = []
    ordered = sorted(windows, key=lambda w: (w.mutex_domain, w.start_utc, w.end_utc, w.exp_id))
    for i in range(len(ordered)):
        win_a = ordered[i]
        if win_a.end_utc <= win_a.start_utc:
            continue
        for j in range(i + 1, len(ordered)):
            win_b = ordered[j]
            if win_b.mutex_domain != win_a.mutex_domain:
                break
            if win_b.end_utc <= win_b.start_utc:
                continue
            ov_start = max(win_a.start_utc, win_b.start_utc)
            ov_end = min(win_a.end_utc, win_b.end_utc)
            if ov_start < ov_end:
                warnings.append(
                    WindowOverlapWarning(
                        mutex_domain=win_a.mutex_domain,
                        exp_id_a=win_a.exp_id,
                        exp_id_b=win_b.exp_id,
                        overlap_start_utc=ov_start,
                        overlap_end_utc=ov_end,
                        overlap_seconds=ov_end - ov_start,
                    )
                )
    return warnings


class WatchReqRouterService:
    """Service parsing horology dispatch requests and assigning salted layer buckets."""

    def __init__(self, total_buckets: int = DEFAULT_TOTAL_BUCKETS) -> None:
        self.total_buckets = total_buckets

    def normalize_request(self, raw_payload: dict[str, Any]) -> DispatchRouteRequest:
        """Validate and clean raw dispatch payload into a DispatchRouteRequest."""
        if not isinstance(raw_payload, dict):
            raise ValueError("raw_payload must be a dictionary")
        request_id = normalize_horology_text(str(raw_payload.get("request_id", "")))
        dispatcher_id = normalize_horology_text(str(raw_payload.get("dispatcher_id", "")))
        if not request_id or not dispatcher_id:
            raise ValueError("request_id and dispatcher_id are required")

        raw_caliber = str(raw_payload.get("caliber_raw") or raw_payload.get("caliber") or "")
        complication = str(raw_payload.get("complication", "three_hand_date"))
        target_cosc = float(raw_payload.get("target_cosc_sec_day", 4.0))
        caliber_spec = parse_caliber_spec(raw_caliber, complication, target_cosc)

        ts_raw = raw_payload.get("timestamp")
        if ts_raw is None:
            raise ValueError("timestamp is required")
        timestamp_utc = int(ts_raw) if isinstance(ts_raw, int) else parse_utc_epoch(str(ts_raw))

        logits_raw = raw_payload.get("risk_logits", (1.2, 0.0, -1.0))
        logits = tuple(float(x) for x in logits_raw)
        if not logits or any(not math.isfinite(x) for x in logits):
            raise ValueError("risk_logits must contain finite numeric entries")

        rate_error = float(raw_payload.get("rate_error_sec_day", 1.8))
        rework_days = float(raw_payload.get("rework_days", 14.0))
        routing_key = f"{dispatcher_id}:{caliber_spec.caliber_code}:{request_id}"

        return DispatchRouteRequest(
            request_id=request_id,
            dispatcher_id=dispatcher_id,
            caliber_spec=caliber_spec,
            timestamp_utc=timestamp_utc,
            routing_key=routing_key,
            risk_logits=logits,
            rate_error_sec_day=rate_error,
            rework_days=rework_days,
        )

    def route_request(
        self,
        raw_payload: dict[str, Any],
        layers: Sequence[dict[str, Any]],
        experiments: Sequence[dict[str, Any]],
        config_hash: str = "seed",
        status_overrides: dict[str, str] | None = None,
    ) -> RoutedDispatchDecision:
        """Route a cleaned dispatch request across active half-open experiment layers."""
        req = self.normalize_request(raw_payload)
        layer_map = {str(layer["layer_id"]): dict(layer) for layer in layers}
        mutex_domain_by_layer = {
            lid: str(info.get("mutex_domain", lid)) for lid, info in layer_map.items()
        }

        windows: list[ExperimentFlightWindow] = []
        for exp in experiments:
            win = ExperimentFlightWindow.from_dict(exp, mutex_domain_by_layer)
            if status_overrides and win.exp_id in status_overrides:
                win = ExperimentFlightWindow(
                    exp_id=win.exp_id,
                    layer_id=win.layer_id,
                    mutex_domain=win.mutex_domain,
                    start_utc=win.start_utc,
                    end_utc=win.end_utc,
                    status=status_overrides[win.exp_id],
                    treatment_arm=win.treatment_arm,
                    control_arm=win.control_arm,
                    traffic_ratio=win.traffic_ratio,
                    target_complications=win.target_complications,
                )
            windows.append(win)

        overlaps = tuple(detect_window_overlaps(windows))
        slots: list[LayerBucketSlot] = []
        skipped: list[str] = []

        for win in sorted(windows, key=lambda w: w.exp_id):
            layer_cfg = layer_map.get(win.layer_id, {})
            layer_salt = str(layer_cfg.get("layer_salt", f"default_{win.layer_id}"))
            layer_mode = str(layer_cfg.get("layer_mode", "orthogonal"))
            priority_rank = int(layer_cfg.get("priority_rank", 100))
            layer_weight = int(layer_cfg.get("layer_weight", 50))

            in_window = is_within_half_open(req.timestamp_utc, win.start_utc, win.end_utc)
            complication_match = (
                not win.target_complications
                or req.caliber_spec.complication in win.target_complications
            )
            if not in_window or not complication_match or win.status != "ACTIVE":
                reason = "OUTSIDE_FLIGHT_WINDOW" if not in_window else (
                    "COMPLICATION_MISMATCH" if not complication_match else f"STATUS_{win.status}"
                )
                skipped.append(f"{win.exp_id}:{reason}")
                continue

            bucket_id = salted_sha256_bucket(layer_salt, req.routing_key, self.total_buckets)
            arm = pick_arm_for_bucket(bucket_id, win.traffic_ratio, self.total_buckets)
            slots.append(
                LayerBucketSlot(
                    layer_id=win.layer_id,
                    layer_mode=layer_mode,
                    mutex_domain=win.mutex_domain,
                    exp_id=win.exp_id,
                    bucket_id=bucket_id,
                    assigned_arm=arm,
                    in_flight_window=True,
                    priority_rank=priority_rank,
                    layer_weight=layer_weight,
                )
            )

        return RoutedDispatchDecision(
            request=req,
            active_slots=tuple(slots),
            skipped_windows=tuple(skipped),
            overlap_warnings=overlaps,
            config_hash=config_hash,
        )
