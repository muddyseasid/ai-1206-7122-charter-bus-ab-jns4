"""Contracts for SRM chi-square verification and Welford morning-peak delay reduction."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


class WatchdogInputError(ValueError):
    """Raised when SRM counts, basis-point weights, or delay observations are malformed."""


@dataclass
class WelfordAccumulatorState:
    """Mutable single-pass Welford sufficient statistics state."""

    count: int = 0
    mean: float = 0.0
    m2: float = 0.0
    min_value: float | None = None
    max_value: float | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize accumulator state."""
        return asdict(self)


@dataclass(frozen=True)
class WelfordSummary:
    """Immutable variance, standard deviation, and zero-variance safe diagnostic summary."""

    count: int
    mean: float
    sample_variance: float
    population_variance: float
    sample_std: float
    min_value: float | None
    max_value: float | None
    variance_status: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize Welford summary."""
        return asdict(self)


@dataclass(frozen=True)
class SrmChiSquareResult:
    """Sample Ratio Mismatch chi-square hypothesis test verdict."""

    total_observed: int
    degrees_of_freedom: int
    chi_square_stat: float
    p_value: float
    alpha: float
    srm_detected: bool
    status: str
    expected_counts: dict[str, float] = field(default_factory=dict)
    observed_counts: dict[str, int] = field(default_factory=dict)
    max_rel_deviation: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """Serialize SRM result."""
        return asdict(self)


@dataclass(frozen=True)
class GuardrailWatchdogReport:
    """Combined SRM and Welford delay variance watchdog report."""

    srm: SrmChiSquareResult
    delay_summary: WelfordSummary
    baseline_z_score: float
    z_score_status: str
    healthy: bool

    def to_dict(self) -> dict[str, Any]:
        """Serialize combined watchdog report."""
        return {
            "srm": self.srm.to_dict(),
            "delay_summary": self.delay_summary.to_dict(),
            "baseline_z_score": self.baseline_z_score,
            "z_score_status": self.z_score_status,
            "healthy": self.healthy,
        }
