"""Contracts and status classifications for charter bus commute uplift evaluation."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any


class UpliftEvalError(ValueError):
    """Raised when experiment bucket observations contain negative or inconsistent counts."""


class BucketStatus(str, Enum):
    """Explicit classification isolating empty buckets from zero-delay healthy buckets."""

    EMPTY_BUCKET = "EMPTY_BUCKET"
    ZERO_DELAY_BUCKET = "ZERO_DELAY_BUCKET"
    ACTIVE_NOMINAL = "ACTIVE_NOMINAL"


@dataclass(frozen=True)
class BucketMetricObservation:
    """Raw trip and seat capacity counts observed in one experiment bucket."""

    bucket_name: str
    total_trips: int
    ontime_trips: int
    occupied_seats: int
    total_seats: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize raw bucket observation."""
        return asdict(self)


@dataclass(frozen=True)
class BucketMetricSummary:
    """Computed on-time rate, delay rate, seat occupancy rate, and Wilson CIs for one bucket."""

    bucket_name: str
    status: BucketStatus
    total_trips: int
    ontime_trips: int
    delayed_trips: int
    occupied_seats: int
    total_seats: int
    ontime_rate: float | None
    ontime_ci: tuple[float, float] | None
    delay_rate: float | None
    delay_ci: tuple[float, float] | None
    seat_occupancy_rate: float | None
    seat_occupancy_ci: tuple[float, float] | None

    def to_dict(self) -> dict[str, Any]:
        """Serialize computed bucket summary."""
        return {
            "bucket_name": self.bucket_name,
            "status": self.status.value,
            "total_trips": self.total_trips,
            "ontime_trips": self.ontime_trips,
            "delayed_trips": self.delayed_trips,
            "occupied_seats": self.occupied_seats,
            "total_seats": self.total_seats,
            "ontime_rate": self.ontime_rate,
            "ontime_ci": list(self.ontime_ci) if self.ontime_ci else None,
            "delay_rate": self.delay_rate,
            "delay_ci": list(self.delay_ci) if self.delay_ci else None,
            "seat_occupancy_rate": self.seat_occupancy_rate,
            "seat_occupancy_ci": list(self.seat_occupancy_ci) if self.seat_occupancy_ci else None,
        }


@dataclass(frozen=True)
class MetricComparisonResult:
    """Treatment-vs-control uplift estimate with difference CI and zero-baseline safety."""

    metric_name: str
    treatment_bucket: str
    control_bucket: str
    status: str
    control_rate: float | None
    treatment_rate: float | None
    absolute_diff: float | None
    diff_ci: tuple[float, float] | None
    relative_uplift: float | None
    statistically_significant: bool

    def to_dict(self) -> dict[str, Any]:
        """Serialize metric comparison result."""
        return {
            "metric_name": self.metric_name,
            "treatment_bucket": self.treatment_bucket,
            "control_bucket": self.control_bucket,
            "status": self.status,
            "control_rate": self.control_rate,
            "treatment_rate": self.treatment_rate,
            "absolute_diff": self.absolute_diff,
            "diff_ci": list(self.diff_ci) if self.diff_ci else None,
            "relative_uplift": self.relative_uplift,
            "statistically_significant": self.statistically_significant,
        }


@dataclass(frozen=True)
class UpliftEvaluationReport:
    """Full uplift report across all buckets with safe empty/zero-delay isolation."""

    control_bucket: str
    buckets: dict[str, BucketMetricSummary]
    comparisons: tuple[MetricComparisonResult, ...]
    skipped_empty_buckets: tuple[str, ...]
    zero_delay_buckets: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """Serialize full uplift report."""
        return {
            "control_bucket": self.control_bucket,
            "buckets": {k: v.to_dict() for k, v in self.buckets.items()},
            "comparisons": [c.to_dict() for c in self.comparisons],
            "skipped_empty_buckets": list(self.skipped_empty_buckets),
            "zero_delay_buckets": list(self.zero_delay_buckets),
        }
