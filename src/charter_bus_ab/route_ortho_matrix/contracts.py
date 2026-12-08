"""Contracts and exceptions for orthogonal route slot matrix and conflict arbitration."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any


TOTAL_BASIS_POINTS = 10000


class OrthoMatrixError(ValueError):
    """Base validation error for orthogonal layer compilation or window parsing."""


class WindowConflictError(OrthoMatrixError):
    """Raised when active experiments overlap inside the same mutex corridor domain."""

    def __init__(self, message: str, conflicts: tuple[WindowConflict, ...] = ()) -> None:
        super().__init__(message)
        self.conflicts = conflicts


@dataclass(frozen=True)
class VariantSlice:
    """Contiguous half-open [bps_start, bps_end) slot allocation for one experiment variant."""

    name: str
    weight: float
    bps_allocation: int
    bps_start: int
    bps_end: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize variant slice to dictionary."""
        return asdict(self)


@dataclass(frozen=True)
class ExperimentSpec:
    """Parsed experiment definition with UTC boundaries and variant weights."""

    experiment_id: str
    mutex_domain: str
    priority: int
    specificity: int
    start_utc: datetime
    end_utc: datetime
    corridor_tags: tuple[str, ...]
    variants: tuple[tuple[str, float], ...]

    def to_dict(self) -> dict[str, Any]:
        """Serialize experiment specification with ISO UTC timestamps."""
        return {
            "experiment_id": self.experiment_id,
            "mutex_domain": self.mutex_domain,
            "priority": self.priority,
            "specificity": self.specificity,
            "start_utc": self.start_utc.isoformat().replace("+00:00", "Z"),
            "end_utc": self.end_utc.isoformat().replace("+00:00", "Z"),
            "corridor_tags": list(self.corridor_tags),
            "variants": [{"name": n, "weight": w} for n, w in self.variants],
        }


@dataclass(frozen=True)
class CompiledExperiment:
    """Experiment specification enriched with conserved 10000-bps variant slices."""

    spec: ExperimentSpec
    slices: tuple[VariantSlice, ...]

    def pick_variant(self, bps: int) -> VariantSlice:
        """Select the unique variant slice satisfying bps_start <= bps < bps_end."""
        if bps < 0 or bps >= TOTAL_BASIS_POINTS:
            raise OrthoMatrixError(f"Basis point value out of range [0, {TOTAL_BASIS_POINTS}): {bps}")
        for vslice in self.slices:
            if vslice.bps_start <= bps < vslice.bps_end:
                return vslice
        raise OrthoMatrixError(f"No variant slice covers bps={bps} in {self.spec.experiment_id}")


@dataclass(frozen=True)
class WindowConflict:
    """Detected overlap between two experiments sharing a mutex domain."""

    mutex_domain: str
    first_experiment_id: str
    second_experiment_id: str
    overlap_start_utc: str
    overlap_end_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize window conflict record."""
        return asdict(self)


@dataclass(frozen=True)
class CompiledLayerMatrix:
    """Cached orthogonal layer routing table bound to a specific config_hash."""

    layer_id: str
    layer_type: str
    salt: str
    config_hash: str
    experiments: tuple[CompiledExperiment, ...]
    conflicts: tuple[WindowConflict, ...]


@dataclass(frozen=True)
class LayerAssignmentDecision:
    """Order-independent assignment verdict for a single orthogonal layer."""

    layer_id: str
    config_hash: str
    bps: int
    experiment_id: str | None
    variant_name: str | None
    mutex_domain: str | None
    matched_candidates: tuple[str, ...] = ()
    arbitration_reason: str = "matched"
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize layer assignment decision."""
        return asdict(self)


@dataclass(frozen=True)
class MatrixCacheStats:
    """Runtime statistics for the config_hash-bound layer matrix cache."""

    config_hash: str
    cached_entries: int
    hits: int
    misses: int
    invalidations: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize cache stats."""
        return asdict(self)
