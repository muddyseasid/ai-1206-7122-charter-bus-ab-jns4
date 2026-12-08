"""Data contracts and state definitions for the charter bus on-time fault breaker."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any


class BreakerConfigError(ValueError):
    """Raised when circuit-breaker thresholds, logits, or trip metrics are invalid."""


class BreakerPhase(str, Enum):
    """Lifecycle states of the morning-peak delay & full-load miss fault breaker."""

    CLOSED = "CLOSED"
    DEGRADED_WARN = "DEGRADED_WARN"
    OPEN_TRIPPED = "OPEN_TRIPPED"
    ROLLED_BACK = "ROLLED_BACK"
    HALF_OPEN_PROBE = "HALF_OPEN_PROBE"


@dataclass(frozen=True)
class BreakerPolicy:
    """Threshold and OOD calibration parameters bound to an experiment config_hash."""

    warn_delay_rate: float = 0.08
    trip_delay_rate: float = 0.14
    warn_full_load_miss_rate: float = 0.05
    trip_full_load_miss_rate: float = 0.10
    min_trip_samples: int = 20
    temperature: float = 1.25
    free_energy_ood_threshold: float = 2.50
    min_stop_density_per_km: float = 0.2
    max_stop_density_per_km: float = 4.5

    def to_dict(self) -> dict[str, Any]:
        """Serialize breaker policy parameters."""
        return asdict(self)


@dataclass(frozen=True)
class LogitCalibrationResult:
    """Numerically stable shifted LogSumExp, Softmax probabilities, and Helmholtz free energy."""

    logits: tuple[float, ...]
    temperature: float
    shifted_max: float
    log_sum_exp: float
    probabilities: tuple[float, ...]
    free_energy: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize calibration result."""
        return asdict(self)


@dataclass(frozen=True)
class OodAssessment:
    """Out-of-distribution tidal traffic rejection verdict."""

    rejected: bool
    reason_code: str
    free_energy: float
    free_energy_threshold: float
    anomalies: tuple[str, ...]
    calibration: LogitCalibrationResult

    def to_dict(self) -> dict[str, Any]:
        """Serialize OOD assessment."""
        return {
            "rejected": self.rejected,
            "reason_code": self.reason_code,
            "free_energy": self.free_energy,
            "free_energy_threshold": self.free_energy_threshold,
            "anomalies": list(self.anomalies),
            "calibration": self.calibration.to_dict(),
        }


@dataclass(frozen=True)
class BreakerEvaluation:
    """Circuit-breaker state transition verdict for morning-peak delay and miss metrics."""

    config_hash: str
    previous_phase: BreakerPhase
    next_phase: BreakerPhase
    should_trip: bool
    should_rollback: bool
    total_trips: int
    delayed_trips: int
    full_load_missed_trips: int
    delay_rate: float
    full_load_miss_rate: float
    reasons: tuple[str, ...]
    ood_assessment: OodAssessment | None = None
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize breaker evaluation verdict."""
        return {
            "config_hash": self.config_hash,
            "previous_phase": self.previous_phase.value,
            "next_phase": self.next_phase.value,
            "should_trip": self.should_trip,
            "should_rollback": self.should_rollback,
            "total_trips": self.total_trips,
            "delayed_trips": self.delayed_trips,
            "full_load_missed_trips": self.full_load_missed_trips,
            "delay_rate": self.delay_rate,
            "full_load_miss_rate": self.full_load_miss_rate,
            "reasons": list(self.reasons),
            "ood_assessment": self.ood_assessment.to_dict() if self.ood_assessment else None,
            "cache_hit": self.cache_hit,
        }


@dataclass(frozen=True)
class BreakerCacheStats:
    """Runtime statistics for the config_hash-bound breaker policy cache."""

    config_hash: str
    cached_policies: int
    hits: int
    misses: int
    invalidations: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize breaker cache stats."""
        return asdict(self)
