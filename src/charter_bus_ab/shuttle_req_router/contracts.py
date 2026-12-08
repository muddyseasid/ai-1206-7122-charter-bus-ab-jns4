"""Data contracts and validation exceptions for shuttle dispatch request routing."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


DEFAULT_TIDAL_DIRECTIONS: tuple[str, ...] = (
    "inbound_morning",
    "outbound_evening",
    "bidirectional_loop",
)

DEFAULT_ALLOWED_SEATS: tuple[int, ...] = (19, 33, 45, 53)


class RouteRequestValidationError(ValueError):
    """Raised when a shuttle dispatch recommendation request fails schema or domain validation."""

    def __init__(self, message: str, field_name: str | None = None) -> None:
        super().__init__(message)
        self.field_name = field_name


@dataclass(frozen=True)
class RouterPolicy:
    """Domain bounds and hashing defaults for shuttle request routing."""

    allowed_tidal_directions: tuple[str, ...] = DEFAULT_TIDAL_DIRECTIONS
    allowed_vehicle_seats: tuple[int, ...] = DEFAULT_ALLOWED_SEATS
    min_stop_density_per_km: float = 0.2
    max_stop_density_per_km: float = 4.5
    default_salt: str = "park-commute-2026-ortho"
    total_basis_points: int = 10000


@dataclass(frozen=True)
class ShuttleDispatchRequest:
    """Canonicalized enterprise charter shuttle dispatch recommendation request."""

    dispatch_id: str
    commuter_id: str
    corridor_id: str
    stop_density_per_km: float
    tidal_direction: str
    vehicle_seats: int
    metro_hub: str
    departure_slot: str
    traffic_unit: str = "commuter"
    risk_logits: tuple[float, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Convert request record to a JSON-serializable dictionary."""
        return asdict(self)


@dataclass(frozen=True)
class NormalizedDispatchFeatures:
    """Normalized numerical and categorical features derived from a single dispatch request."""

    dispatch_id: str
    unit_key: str
    corridor_tag: str
    density_band: str
    coach_tier: str
    metro_hub_code: str
    departure_minutes: int
    is_morning_rush: bool
    capacity_pressure_index: float

    def to_dict(self) -> dict[str, Any]:
        """Convert normalized features to a JSON-serializable dictionary."""
        return asdict(self)


@dataclass(frozen=True)
class BucketRoutingResult:
    """Deterministic SHA-256 salted bucket output for one dispatch request."""

    dispatch_id: str
    unit_key: str
    corridor_id: str
    layer_bps: dict[str, int] = field(default_factory=dict)
    layer_digests: dict[str, str] = field(default_factory=dict)
    features: NormalizedDispatchFeatures | None = None
    risk_logits: tuple[float, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Convert routing result to a JSON-serializable dictionary."""
        payload = asdict(self)
        return payload
