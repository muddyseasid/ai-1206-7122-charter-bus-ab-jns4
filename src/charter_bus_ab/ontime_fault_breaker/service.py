"""Shifted LogSumExp/Softmax risk calibration, Helmholtz free-energy OOD gate, and fault breaker."""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from charter_bus_ab.ontime_fault_breaker.contracts import (
    BreakerCacheStats,
    BreakerConfigError,
    BreakerEvaluation,
    BreakerPhase,
    BreakerPolicy,
    LogitCalibrationResult,
    OodAssessment,
)


def _validate_logits(logits: Sequence[float], temperature: float) -> list[float]:
    if not logits:
        raise BreakerConfigError("logits sequence must not be empty")
    if isinstance(temperature, bool) or not isinstance(temperature, (int, float)) or not math.isfinite(float(temperature)) or float(temperature) <= 0.0:
        raise BreakerConfigError(f"temperature must be finite and positive, got {temperature!r}")
    t = float(temperature)
    scaled: list[float] = []
    for idx, val in enumerate(logits):
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
            raise BreakerConfigError(f"logits[{idx}] must be finite numeric, got {val!r}")
        scaled.append(float(val) / t)
    return scaled


def shifted_logsumexp(logits: Sequence[float], temperature: float = 1.0) -> float:
    """Compute log(sum(exp(z_i / T))) stabilized by subtracting max(z_i / T)."""
    scaled = _validate_logits(logits, temperature)
    max_val = max(scaled)
    sum_exp = sum(math.exp(v - max_val) for v in scaled)
    return max_val + math.log(sum_exp)


def shifted_softmax(logits: Sequence[float], temperature: float = 1.0) -> tuple[float, ...]:
    """Compute overflow- and underflow-safe Softmax probabilities via max-shifted LogSumExp."""
    scaled = _validate_logits(logits, temperature)
    max_val = max(scaled)
    lse = max_val + math.log(sum(math.exp(v - max_val) for v in scaled))
    probs = tuple(math.exp(v - lse) for v in scaled)
    return probs


def helmholtz_free_energy(logits: Sequence[float], temperature: float = 1.0) -> float:
    """Compute Helmholtz free energy F(z) = -T * LogSumExp(z / T) for OOD detection."""
    t = float(temperature)
    lse = shifted_logsumexp(logits, temperature=t)
    return -t * lse


class OntimeFaultBreakerService:
    """Config-hash-cached fault breaker with shifted Softmax calibration and OOD tidal rejection."""

    def __init__(self, initial_config_hash: str = "seed-init") -> None:
        self._config_hash = initial_config_hash
        self._policy_cache: dict[str, BreakerPolicy] = {}
        self._hits = 0
        self._misses = 0
        self._invalidations = 0

    @property
    def config_hash(self) -> str:
        """Current active config_hash bound to cached breaker policies."""
        return self._config_hash

    def invalidate_cache(self, new_config_hash: str) -> int:
        """Evict cached policies when upstream experiment registry changes config_hash."""
        evicted = len(self._policy_cache)
        self._policy_cache.clear()
        self._config_hash = new_config_hash
        self._invalidations += 1
        return evicted

    def cache_stats(self) -> BreakerCacheStats:
        """Return policy cache diagnostics."""
        return BreakerCacheStats(
            config_hash=self._config_hash,
            cached_policies=len(self._policy_cache),
            hits=self._hits,
            misses=self._misses,
            invalidations=self._invalidations,
        )

    def resolve_policy(
        self,
        policy_dict: Mapping[str, Any] | None = None,
        config_hash: str | None = None,
    ) -> tuple[BreakerPolicy, bool]:
        """Parse and cache BreakerPolicy under the active config_hash."""
        effective_hash = config_hash or self._config_hash
        if effective_hash != self._config_hash:
            self.invalidate_cache(effective_hash)

        if effective_hash in self._policy_cache:
            self._hits += 1
            return self._policy_cache[effective_hash], True

        self._misses += 1
        cfg = policy_dict or {}
        breaker_cfg = cfg.get("breaker", cfg)
        router_cfg = cfg.get("router", {})
        policy = BreakerPolicy(
            warn_delay_rate=float(breaker_cfg.get("warn_delay_rate", 0.08)),
            trip_delay_rate=float(breaker_cfg.get("trip_delay_rate", 0.14)),
            warn_full_load_miss_rate=float(breaker_cfg.get("warn_full_load_miss_rate", 0.05)),
            trip_full_load_miss_rate=float(breaker_cfg.get("trip_full_load_miss_rate", 0.10)),
            min_trip_samples=int(cfg.get("min_trip_samples", breaker_cfg.get("min_trip_samples", 20))),
            temperature=float(breaker_cfg.get("temperature", 1.25)),
            free_energy_ood_threshold=float(breaker_cfg.get("free_energy_ood_threshold", 2.50)),
            min_stop_density_per_km=float(router_cfg.get("min_stop_density_per_km", 0.2)),
            max_stop_density_per_km=float(router_cfg.get("max_stop_density_per_km", 4.5)),
        )
        self._validate_policy(policy)
        self._policy_cache[effective_hash] = policy
        return policy, False

    def calibrate_logits(
        self,
        logits: Sequence[float],
        temperature: float = 1.25,
    ) -> LogitCalibrationResult:
        """Calibrate extreme risk logits via shifted LogSumExp/Softmax and compute free energy."""
        scaled = _validate_logits(logits, temperature)
        shifted_max = max(scaled)
        lse = shifted_max + math.log(sum(math.exp(v - shifted_max) for v in scaled))
        probs = tuple(math.exp(v - lse) for v in scaled)
        free_energy = -float(temperature) * lse
        return LogitCalibrationResult(
            logits=tuple(float(x) for x in logits),
            temperature=float(temperature),
            shifted_max=shifted_max,
            log_sum_exp=lse,
            probabilities=probs,
            free_energy=free_energy,
        )

    def assess_ood_tidal_traffic(
        self,
        logits: Sequence[float],
        stop_density_per_km: float | None = None,
        departure_minutes: int | None = None,
        policy_dict: Mapping[str, Any] | None = None,
        config_hash: str | None = None,
    ) -> OodAssessment:
        """Reject out-of-distribution tidal demand or flat-negative noise via Helmholtz free energy."""
        policy, _ = self.resolve_policy(policy_dict=policy_dict, config_hash=config_hash)
        effective_logits = tuple(logits) if logits else (3.5, 1.0, -1.0, -2.0)
        cal = self.calibrate_logits(effective_logits, temperature=policy.temperature)

        anomalies: list[str] = []
        if cal.free_energy > policy.free_energy_ood_threshold:
            anomalies.append(
                f"free_energy={cal.free_energy:.4f} > threshold={policy.free_energy_ood_threshold:.4f}"
            )
        if stop_density_per_km is not None:
            if stop_density_per_km < policy.min_stop_density_per_km or stop_density_per_km > policy.max_stop_density_per_km:
                anomalies.append(
                    f"stop_density={stop_density_per_km:.3f} outside [{policy.min_stop_density_per_km}, {policy.max_stop_density_per_km}]"
                )
        if departure_minutes is not None and (departure_minutes < 5 * 60 or departure_minutes > 23 * 60):
            anomalies.append(f"off_hours_tidal_slot_min={departure_minutes}")

        if anomalies:
            reason_code = "OOD_TIDAL_SURGE" if cal.free_energy > policy.free_energy_ood_threshold else "OOD_DOMAIN_BOUNDS"
            return OodAssessment(
                rejected=True,
                reason_code=reason_code,
                free_energy=cal.free_energy,
                free_energy_threshold=policy.free_energy_ood_threshold,
                anomalies=tuple(anomalies),
                calibration=cal,
            )
        return OodAssessment(
            rejected=False,
            reason_code="IN_DISTRIBUTION_NOMINAL",
            free_energy=cal.free_energy,
            free_energy_threshold=policy.free_energy_ood_threshold,
            anomalies=(),
            calibration=cal,
        )

    def evaluate_breaker(
        self,
        total_trips: int,
        delayed_trips: int,
        full_load_missed_trips: int,
        current_phase: BreakerPhase | str = BreakerPhase.CLOSED,
        risk_logits: Sequence[float] | None = None,
        stop_density_per_km: float | None = None,
        departure_minutes: int | None = None,
        policy_dict: Mapping[str, Any] | None = None,
        config_hash: str | None = None,
    ) -> BreakerEvaluation:
        """Evaluate delay rate & full-load miss rate and transition the fault-breaker state machine."""
        if isinstance(total_trips, bool) or not isinstance(total_trips, int) or total_trips < 0:
            raise BreakerConfigError("total_trips must be a non-negative integer")
        if isinstance(delayed_trips, bool) or not isinstance(delayed_trips, int) or delayed_trips < 0 or delayed_trips > total_trips:
            raise BreakerConfigError("delayed_trips must satisfy 0 <= delayed_trips <= total_trips")
        if isinstance(full_load_missed_trips, bool) or not isinstance(full_load_missed_trips, int) or full_load_missed_trips < 0 or full_load_missed_trips > total_trips:
            raise BreakerConfigError("full_load_missed_trips must satisfy 0 <= full_load_missed_trips <= total_trips")

        prev_phase = current_phase if isinstance(current_phase, BreakerPhase) else BreakerPhase(str(current_phase))
        policy, cache_hit = self.resolve_policy(policy_dict=policy_dict, config_hash=config_hash)

        delay_rate = (float(delayed_trips) / float(total_trips)) if total_trips > 0 else 0.0
        miss_rate = (float(full_load_missed_trips) / float(total_trips)) if total_trips > 0 else 0.0

        ood_result: OodAssessment | None = None
        if risk_logits is not None or stop_density_per_km is not None or departure_minutes is not None:
            ood_result = self.assess_ood_tidal_traffic(
                logits=risk_logits or (),
                stop_density_per_km=stop_density_per_km,
                departure_minutes=departure_minutes,
                policy_dict=policy_dict,
                config_hash=config_hash,
            )

        reasons: list[str] = []
        if total_trips < policy.min_trip_samples:
            reasons.append(f"insufficient_trips:{total_trips}<{policy.min_trip_samples}")
            next_phase = prev_phase
            if ood_result and ood_result.rejected:
                reasons.append(ood_result.reason_code)
            return BreakerEvaluation(
                config_hash=self._config_hash,
                previous_phase=prev_phase,
                next_phase=next_phase,
                should_trip=False,
                should_rollback=False,
                total_trips=total_trips,
                delayed_trips=delayed_trips,
                full_load_missed_trips=full_load_missed_trips,
                delay_rate=round(delay_rate, 6),
                full_load_miss_rate=round(miss_rate, 6),
                reasons=tuple(reasons),
                ood_assessment=ood_result,
                cache_hit=cache_hit,
            )

        trip_breached = False
        warn_breached = False
        if delay_rate >= policy.trip_delay_rate:
            trip_breached = True
            reasons.append(f"delay_rate={delay_rate:.4f}>={policy.trip_delay_rate:.4f}")
        elif delay_rate >= policy.warn_delay_rate:
            warn_breached = True
            reasons.append(f"delay_warn={delay_rate:.4f}>={policy.warn_delay_rate:.4f}")

        if miss_rate >= policy.trip_full_load_miss_rate:
            trip_breached = True
            reasons.append(f"full_load_miss_rate={miss_rate:.4f}>={policy.trip_full_load_miss_rate:.4f}")
        elif miss_rate >= policy.warn_full_load_miss_rate:
            warn_breached = True
            reasons.append(f"full_load_miss_warn={miss_rate:.4f}>={policy.warn_full_load_miss_rate:.4f}")

        if ood_result and ood_result.rejected:
            reasons.append(ood_result.reason_code)

        if trip_breached:
            next_phase = BreakerPhase.OPEN_TRIPPED
            should_trip = True
            should_rollback = True
        elif warn_breached or (ood_result is not None and ood_result.rejected):
            next_phase = BreakerPhase.DEGRADED_WARN if prev_phase != BreakerPhase.OPEN_TRIPPED else BreakerPhase.OPEN_TRIPPED
            should_trip = False
            should_rollback = False
        else:
            next_phase = BreakerPhase.CLOSED
            should_trip = False
            should_rollback = False
            reasons.append("metrics_within_guardrails")

        return BreakerEvaluation(
            config_hash=self._config_hash,
            previous_phase=prev_phase,
            next_phase=next_phase,
            should_trip=should_trip,
            should_rollback=should_rollback,
            total_trips=total_trips,
            delayed_trips=delayed_trips,
            full_load_missed_trips=full_load_missed_trips,
            delay_rate=round(delay_rate, 6),
            full_load_miss_rate=round(miss_rate, 6),
            reasons=tuple(reasons),
            ood_assessment=ood_result,
            cache_hit=cache_hit,
        )

    @staticmethod
    def _validate_policy(policy: BreakerPolicy) -> None:
        if not (0.0 <= policy.warn_delay_rate <= policy.trip_delay_rate <= 1.0):
            raise BreakerConfigError("Delay thresholds must satisfy 0 <= warn <= trip <= 1")
        if not (0.0 <= policy.warn_full_load_miss_rate <= policy.trip_full_load_miss_rate <= 1.0):
            raise BreakerConfigError("Miss thresholds must satisfy 0 <= warn <= trip <= 1")
        if policy.temperature <= 0.0:
            raise BreakerConfigError("temperature must be positive")
        if policy.min_trip_samples < 1:
            raise BreakerConfigError("min_trip_samples must be >= 1")
