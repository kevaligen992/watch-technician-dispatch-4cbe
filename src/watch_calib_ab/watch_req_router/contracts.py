"""Public contracts and domain primitives for watch request routing."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import re
import unicodedata
from typing import Any

ZERO_WIDTH_RE = re.compile(r"[\ufeff\u200b\u200c\u200d\u200e\u200f\u2060\ufeff]")
CALIBER_CODE_RE = re.compile(
    r"(?:CAL(?:IBER)?\.?\s*[-:]?\s*|ETA\s*[-:]?\s*|VALJOUX\s*[-:]?\s*)([A-Z0-9]{2,8}(?:[-/][A-Z0-9]{1,4})?)",
    re.IGNORECASE,
)

COMPLICATION_TIERS: dict[str, int] = {
    "three_hand_date": 1,
    "gmt": 2,
    "chronograph": 3,
    "rattrapante": 4,
    "tourbillon": 5,
    "perpetual_calendar": 5,
    "minute_repeater": 6,
}

DEFAULT_TOTAL_BUCKETS = 10000


def normalize_horology_text(raw: str) -> str:
    """Strip BOM/zero-width chars, apply NFKC full-width normalization, and collapse spaces."""
    if not isinstance(raw, str):
        raise ValueError("Expected string input for horology text normalization")
    cleaned = ZERO_WIDTH_RE.sub("", raw)
    cleaned = unicodedata.normalize("NFKC", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def parse_utc_epoch(iso_timestamp: str) -> int:
    """Parse timezone-aware ISO-8601 timestamp into integer UTC epoch seconds."""
    text = normalize_horology_text(iso_timestamp)
    if not text:
        raise ValueError("Empty timestamp string")
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise ValueError(f"Timestamp must include explicit timezone offset or 'Z': {iso_timestamp}")
    return int(dt.astimezone(timezone.utc).timestamp())


def is_within_half_open(ts_utc: int, start_utc: int, end_utc: int) -> bool:
    """Evaluate half-open interval membership [start_utc, end_utc)."""
    if end_utc <= start_utc:
        return False
    return start_utc <= ts_utc < end_utc


@dataclass(frozen=True)
class NormalizedCaliberSpec:
    """Normalized caliber identifier, complication tier, and precision grade."""

    raw_caliber: str
    caliber_code: str
    caliber_family: str
    complication: str
    complication_tier: int
    precision_grade: str
    target_cosc_sec_day: float


@dataclass(frozen=True)
class ExperimentFlightWindow:
    """UTC half-open experiment flight window bound to a layer and mutex domain."""

    exp_id: str
    layer_id: str
    mutex_domain: str
    start_utc: int
    end_utc: int
    status: str
    treatment_arm: str
    control_arm: str
    traffic_ratio: dict[str, float]
    target_complications: tuple[str, ...] = ()

    @classmethod
    def from_dict(
        cls,
        raw: dict[str, Any],
        mutex_domain_by_layer: dict[str, str],
    ) -> "ExperimentFlightWindow":
        start_val = raw.get("start_utc")
        end_val = raw.get("end_utc")
        start_utc = int(start_val) if isinstance(start_val, int) else parse_utc_epoch(str(start_val))
        end_utc = int(end_val) if isinstance(end_val, int) else parse_utc_epoch(str(end_val))
        layer_id = str(raw["layer_id"])
        mutex_domain = str(raw.get("mutex_domain") or mutex_domain_by_layer.get(layer_id, layer_id))
        ratios = {str(k): float(v) for k, v in dict(raw.get("traffic_ratio", {})).items()}
        if not ratios:
            ratios = {"control_baseline": 0.5, str(raw["treatment_arm"]): 0.5}
        return cls(
            exp_id=str(raw["exp_id"]),
            layer_id=layer_id,
            mutex_domain=mutex_domain,
            start_utc=start_utc,
            end_utc=end_utc,
            status=str(raw.get("status", "ACTIVE")),
            treatment_arm=str(raw["treatment_arm"]),
            control_arm=str(raw.get("control_arm", "control_baseline")),
            traffic_ratio=ratios,
            target_complications=tuple(str(c) for c in raw.get("target_complications", ())),
        )


@dataclass(frozen=True)
class WindowOverlapWarning:
    """Detected temporal overlap between two experiments sharing a mutex domain."""

    mutex_domain: str
    exp_id_a: str
    exp_id_b: str
    overlap_start_utc: int
    overlap_end_utc: int
    overlap_seconds: int


@dataclass(frozen=True)
class DispatchRouteRequest:
    """Validated and cleaned watch technician dispatch recommendation request."""

    request_id: str
    dispatcher_id: str
    caliber_spec: NormalizedCaliberSpec
    timestamp_utc: int
    routing_key: str
    risk_logits: tuple[float, ...] = field(default_factory=tuple)
    rate_error_sec_day: float = 0.0
    rework_days: float = 0.0


@dataclass(frozen=True)
class LayerBucketSlot:
    """Deterministic SHA-256 salted bucket assignment on a single layer."""

    layer_id: str
    layer_mode: str
    mutex_domain: str
    exp_id: str
    bucket_id: int
    assigned_arm: str
    in_flight_window: bool
    priority_rank: int
    layer_weight: int


@dataclass(frozen=True)
class RoutedDispatchDecision:
    """Complete output of watch request normalization, window check, and salted bucketing."""

    request: DispatchRouteRequest
    active_slots: tuple[LayerBucketSlot, ...]
    skipped_windows: tuple[str, ...]
    overlap_warnings: tuple[WindowOverlapWarning, ...]
    config_hash: str
