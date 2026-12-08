"""Orthogonal slot allocation, UTC half-open window checks, and mutex conflict arbitration."""

from charter_bus_ab.route_ortho_matrix.contracts import (
    TOTAL_BASIS_POINTS,
    CompiledExperiment,
    CompiledLayerMatrix,
    ExperimentSpec,
    LayerAssignmentDecision,
    MatrixCacheStats,
    OrthoMatrixError,
    VariantSlice,
    WindowConflict,
    WindowConflictError,
)
from charter_bus_ab.route_ortho_matrix.service import (
    RouteOrthoMatrixService,
    allocate_basis_points_largest_remainder,
    parse_utc_timestamp,
)

__all__ = [
    "TOTAL_BASIS_POINTS",
    "CompiledExperiment",
    "CompiledLayerMatrix",
    "ExperimentSpec",
    "LayerAssignmentDecision",
    "MatrixCacheStats",
    "OrthoMatrixError",
    "RouteOrthoMatrixService",
    "VariantSlice",
    "WindowConflict",
    "WindowConflictError",
    "allocate_basis_points_largest_remainder",
    "parse_utc_timestamp",
]
