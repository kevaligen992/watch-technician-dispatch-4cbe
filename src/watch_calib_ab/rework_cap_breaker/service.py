"""Automatic rework circuit breaker with ±500 LogSumExp/Softmax and Helmholtz OOD guard."""

from __future__ import annotations

import hashlib
import json
import math
from typing import Sequence

from watch_calib_ab.caliber_ortho_matrix.contracts import ArbitratedLayerMatrix
from watch_calib_ab.timing_srm_monitor.contracts import DEFAULT_WELFORD_EPS

from .contracts import BreakerCacheStats, BreakerDecision, ReworkGuardrailPolicy


def shifted_logsumexp(logits: Sequence[float], temperature: float = 1.0) -> float:
    """Compute temperature-scaled log(sum(exp(x_i / T))) without overflow at ±500."""
    if not logits:
        raise ValueError("logits cannot be empty")
    temp = float(temperature)
    if temp <= 0.0 or not math.isfinite(temp):
        raise ValueError("temperature must be positive and finite")
    scaled = [float(x) / temp for x in logits]
    if any(not math.isfinite(x) for x in scaled):
        raise ValueError("logits must be finite numeric values")
    max_val = max(scaled)
    acc = 0.0
    for val in scaled:
        acc += math.exp(val - max_val)
    return max_val + math.log(acc)


def shifted_softmax(logits: Sequence[float], temperature: float = 1.0) -> tuple[float, ...]:
    """Compute numerically stable temperature-scaled Softmax probabilities over ±500 logits."""
    lse = shifted_logsumexp(logits, temperature=temperature)
    temp = float(temperature)
    probs = [math.exp((float(x) / temp) - lse) for x in logits]
    total = sum(probs)
    if total <= 0.0 or not math.isfinite(total):
        raise ValueError("Degenerate softmax normalization")
    return tuple(p / total for p in probs)


def helmholtz_free_energy(logits: Sequence[float], temperature: float = 1.0) -> float:
    """Compute Helmholtz free energy E(x) = -T * LogSumExp(logits / T)."""
    temp = float(temperature)
    return -temp * shifted_logsumexp(logits, temperature=temp)


class ReworkCapBreakerService:
    """Evaluates 30-day rework guardrails, OOD free-energy gates, and config_hash caching."""

    def __init__(
        self,
        policy: ReworkGuardrailPolicy | None = None,
        initial_config_hash: str = "seed",
    ) -> None:
        self.policy = policy or ReworkGuardrailPolicy()
        self._active_config_hash = initial_config_hash
        self._cache: dict[tuple[str, str], BreakerDecision] = {}
        self._hits = 0
        self._misses = 0
        self._invalidations = 0
        self._invalidation_reasons: list[str] = []

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    def invalidate_cache(self, new_config_hash: str, reason: str = "registry_update") -> int:
        """Invalidate breaker cache entries when config_hash changes."""
        removed = len(self._cache)
        self._cache.clear()
        self._active_config_hash = new_config_hash
        self._invalidations += 1
        self._invalidation_reasons.append(f"{new_config_hash}:{reason}")
        if len(self._invalidation_reasons) > 12:
            self._invalidation_reasons = self._invalidation_reasons[-12:]
        return removed

    def cache_stats(self) -> BreakerCacheStats:
        return BreakerCacheStats(
            active_config_hash=self._active_config_hash,
            entry_count=len(self._cache),
            hits=self._hits,
            misses=self._misses,
            invalidations=self._invalidations,
            last_reasons=tuple(self._invalidation_reasons),
        )

    def compute_telemetry_z_norm(self, rate_error_sec_day: float, rework_days: float) -> float:
        """Compute standardized Euclidean Z-norm against horology baseline statistics."""
        std_rate = math.sqrt((self.policy.std_rate_error ** 2) + DEFAULT_WELFORD_EPS)
        std_days = math.sqrt((self.policy.std_rework_days ** 2) + DEFAULT_WELFORD_EPS)
        z_rate = (float(rate_error_sec_day) - self.policy.mean_rate_error) / std_rate
        z_days = (float(rework_days) - self.policy.mean_rework_days) / std_days
        return math.hypot(z_rate, z_days)

    def evaluate(
        self,
        exp_id: str,
        sample_size: int,
        rework_count: int,
        logits: Sequence[float],
        baseline_rate: float | None = None,
        rate_error_sec_day: float | None = None,
        rework_days: float | None = None,
        config_hash: str | None = None,
        matrix: ArbitratedLayerMatrix | None = None,
    ) -> BreakerDecision:
        """Check 30-day rework thresholds and OOD free energy, tripping to control_baseline on breach."""
        effective_hash = config_hash or (matrix.config_hash if matrix else self._active_config_hash)
        if effective_hash != self._active_config_hash:
            self.invalidate_cache(effective_hash, reason="config_hash_drift")

        n_samples = int(sample_size)
        n_rework = int(rework_count)
        if n_samples < 0 or n_rework < 0 or n_rework > n_samples:
            raise ValueError(
                f"Invalid sample/rework counts: sample_size={n_samples}, rework_count={n_rework}"
            )

        base_rate = self.policy.baseline_rate if baseline_rate is None else float(baseline_rate)
        if not (0.0 <= base_rate <= 1.0) or not math.isfinite(base_rate):
            raise ValueError(f"Invalid baseline_rate: {base_rate}")

        rate_err = self.policy.mean_rate_error if rate_error_sec_day is None else float(rate_error_sec_day)
        rw_days = self.policy.mean_rework_days if rework_days is None else float(rework_days)
        if not math.isfinite(rate_err) or not math.isfinite(rw_days):
            raise ValueError("rate_error_sec_day and rework_days must be finite")

        logits_tuple = tuple(float(x) for x in logits)
        sig_payload = json.dumps(
            {
                "exp_id": exp_id,
                "n": n_samples,
                "r": n_rework,
                "b": round(base_rate, 8),
                "l": [round(x, 6) for x in logits_tuple],
                "re": round(rate_err, 6),
                "rd": round(rw_days, 6),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        sig = hashlib.sha256(sig_payload.encode("utf-8")).hexdigest()[:20]
        cache_key = (effective_hash, sig)
        cached = self._cache.get(cache_key)
        if cached is not None:
            self._hits += 1
            return BreakerDecision(
                exp_id=cached.exp_id,
                config_hash=cached.config_hash,
                sample_size=cached.sample_size,
                rework_count=cached.rework_count,
                rework_rate=cached.rework_rate,
                baseline_rate=cached.baseline_rate,
                relative_uplift=cached.relative_uplift,
                tripped=cached.tripped,
                action=cached.action,
                fallback_arm=cached.fallback_arm,
                trip_reasons=cached.trip_reasons,
                probabilities=cached.probabilities,
                logsumexp_val=cached.logsumexp_val,
                free_energy=cached.free_energy,
                z_norm=cached.z_norm,
                ood_rejected=cached.ood_rejected,
                cache_hit=True,
            )

        self._misses += 1
        probs = shifted_softmax(logits_tuple, temperature=self.policy.temperature)
        lse_val = shifted_logsumexp(logits_tuple, temperature=self.policy.temperature)
        free_energy = -self.policy.temperature * lse_val
        z_norm = self.compute_telemetry_z_norm(rate_err, rw_days)

        ood_by_energy = free_energy > self.policy.free_energy_threshold
        ood_by_znorm = z_norm > self.policy.z_norm_threshold
        ood_rejected = ood_by_energy or ood_by_znorm

        rework_rate = (float(n_rework) / float(n_samples)) if n_samples > 0 else 0.0
        rel_uplift = rework_rate - base_rate

        reasons: list[str] = []
        if ood_by_energy:
            reasons.append("OOD_HELMHOLTZ_FREE_ENERGY_EXCEEDED")
        if ood_by_znorm:
            reasons.append("OOD_TELEMETRY_ZNORM_EXCEEDED")

        if n_samples >= self.policy.min_sample_size:
            if rework_rate > self.policy.max_30d_rework_rate:
                reasons.append("REWORK_CAP_BREACHED")
            if rel_uplift > self.policy.max_relative_uplift:
                reasons.append("REWORK_UPLIFT_EXCEEDED")

        tripped = bool(reasons)
        action = "TRIP_TO_CONTROL" if tripped else "KEEP_EXPERIMENT"
        decision = BreakerDecision(
            exp_id=exp_id,
            config_hash=effective_hash,
            sample_size=n_samples,
            rework_count=n_rework,
            rework_rate=rework_rate,
            baseline_rate=base_rate,
            relative_uplift=rel_uplift,
            tripped=tripped,
            action=action,
            fallback_arm="control_baseline",
            trip_reasons=tuple(reasons),
            probabilities=probs,
            logsumexp_val=lse_val,
            free_energy=free_energy,
            z_norm=z_norm,
            ood_rejected=ood_rejected,
            cache_hit=False,
        )
        self._cache[cache_key] = decision
        return decision
