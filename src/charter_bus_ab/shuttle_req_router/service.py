"""Batch-invariant shuttle request parser and deterministic salted SHA-256 bucketer."""

from __future__ import annotations

import hashlib
import math
import re
from typing import Any, Mapping, Sequence

from charter_bus_ab.shuttle_req_router.contracts import (
    BucketRoutingResult,
    NormalizedDispatchFeatures,
    RouteRequestValidationError,
    RouterPolicy,
    ShuttleDispatchRequest,
)


_SLOT_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{2,80}$")


class ShuttleReqRouterService:
    """Parses shuttle commute dispatch payloads and computes deterministic orthogonal buckets."""

    def __init__(self, policy: RouterPolicy | None = None) -> None:
        self.policy = policy or RouterPolicy()

    @classmethod
    def from_policy_dict(cls, policy_dict: Mapping[str, Any]) -> ShuttleReqRouterService:
        """Construct router service from top-level policy configuration mapping."""
        router_cfg = policy_dict.get("router", policy_dict)
        directions = tuple(str(d) for d in router_cfg.get("allowed_tidal_directions", RouterPolicy.allowed_tidal_directions))
        seats = tuple(int(s) for s in router_cfg.get("allowed_vehicle_seats", RouterPolicy.allowed_vehicle_seats))
        policy = RouterPolicy(
            allowed_tidal_directions=directions,
            allowed_vehicle_seats=seats,
            min_stop_density_per_km=float(router_cfg.get("min_stop_density_per_km", 0.2)),
            max_stop_density_per_km=float(router_cfg.get("max_stop_density_per_km", 4.5)),
            default_salt=str(router_cfg.get("default_salt", "park-commute-2026-ortho")),
            total_basis_points=int(policy_dict.get("total_basis_points", 10000)),
        )
        return cls(policy=policy)

    def parse_request(self, raw: Mapping[str, Any]) -> ShuttleDispatchRequest:
        """Validate and canonicalize a single shuttle dispatch recommendation payload."""
        if not isinstance(raw, Mapping):
            raise RouteRequestValidationError("Request payload must be a JSON object")

        dispatch_id = self._require_identifier(raw.get("dispatch_id"), "dispatch_id")
        commuter_id = self._require_identifier(raw.get("commuter_id"), "commuter_id")
        corridor_id = self._require_identifier(raw.get("corridor_id"), "corridor_id").lower()
        metro_hub = self._require_identifier(raw.get("metro_hub"), "metro_hub").upper()
        departure_slot = self._parse_departure_slot(raw.get("departure_slot"))

        tidal_raw = raw.get("tidal_direction")
        if not isinstance(tidal_raw, str) or tidal_raw.strip().lower() not in self.policy.allowed_tidal_directions:
            raise RouteRequestValidationError(
                f"Unsupported tidal_direction: {tidal_raw!r}",
                field_name="tidal_direction",
            )
        tidal_direction = tidal_raw.strip().lower()

        seats_raw = raw.get("vehicle_seats")
        if isinstance(seats_raw, bool) or not isinstance(seats_raw, int):
            raise RouteRequestValidationError("vehicle_seats must be an integer", field_name="vehicle_seats")
        if seats_raw <= 0 or seats_raw not in self.policy.allowed_vehicle_seats:
            raise RouteRequestValidationError(
                f"Unsupported vehicle_seats {seats_raw}; allowed={self.policy.allowed_vehicle_seats}",
                field_name="vehicle_seats",
            )

        density_raw = raw.get("stop_density_per_km")
        if isinstance(density_raw, bool) or not isinstance(density_raw, (int, float)):
            raise RouteRequestValidationError("stop_density_per_km must be numeric", field_name="stop_density_per_km")
        stop_density = float(density_raw)
        if not math.isfinite(stop_density) or stop_density <= 0.0:
            raise RouteRequestValidationError("stop_density_per_km must be finite and positive", field_name="stop_density_per_km")

        traffic_unit_raw = raw.get("traffic_unit", "commuter")
        if not isinstance(traffic_unit_raw, str) or traffic_unit_raw not in {"commuter", "dispatch", "corridor"}:
            raise RouteRequestValidationError(
                f"Unsupported traffic_unit: {traffic_unit_raw!r}",
                field_name="traffic_unit",
            )

        logits_raw = raw.get("risk_logits", ())
        if not isinstance(logits_raw, (list, tuple)):
            raise RouteRequestValidationError("risk_logits must be a numeric sequence", field_name="risk_logits")
        parsed_logits: list[float] = []
        for idx, item in enumerate(logits_raw):
            if isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(float(item)):
                raise RouteRequestValidationError(
                    f"risk_logits[{idx}] must be a finite number",
                    field_name="risk_logits",
                )
            parsed_logits.append(float(item))

        return ShuttleDispatchRequest(
            dispatch_id=dispatch_id,
            commuter_id=commuter_id,
            corridor_id=corridor_id,
            stop_density_per_km=stop_density,
            tidal_direction=tidal_direction,
            vehicle_seats=seats_raw,
            metro_hub=metro_hub,
            departure_slot=departure_slot,
            traffic_unit=traffic_unit_raw,
            risk_logits=tuple(parsed_logits),
        )

    def normalize_features(self, req: ShuttleDispatchRequest) -> NormalizedDispatchFeatures:
        """Derive deterministic per-request features without cross-request batch statistics."""
        if req.traffic_unit == "commuter":
            unit_key = req.commuter_id
        elif req.traffic_unit == "dispatch":
            unit_key = req.dispatch_id
        else:
            unit_key = f"{req.corridor_id}:{req.metro_hub}"

        if req.stop_density_per_km < 1.0:
            density_band = "express_sparse"
        elif req.stop_density_per_km <= 2.2:
            density_band = "standard_trunk"
        else:
            density_band = "feeder_dense"

        if req.vehicle_seats <= 19:
            coach_tier = "mini_19"
        elif req.vehicle_seats <= 33:
            coach_tier = "mid_33"
        elif req.vehicle_seats <= 45:
            coach_tier = "standard_45"
        else:
            coach_tier = "jumbo_53"

        hh, mm = (int(part) for part in req.departure_slot.split(":"))
        departure_minutes = hh * 60 + mm
        is_morning_rush = 7 * 60 <= departure_minutes <= 9 * 60 + 30
        seat_factor = 45.0 / float(req.vehicle_seats)
        rush_multiplier = 1.25 if (is_morning_rush and req.tidal_direction == "inbound_morning") else 0.90
        pressure = round(req.stop_density_per_km * seat_factor * rush_multiplier, 6)

        return NormalizedDispatchFeatures(
            dispatch_id=req.dispatch_id,
            unit_key=unit_key,
            corridor_tag=req.corridor_id,
            density_band=density_band,
            coach_tier=coach_tier,
            metro_hub_code=req.metro_hub,
            departure_minutes=departure_minutes,
            is_morning_rush=is_morning_rush,
            capacity_pressure_index=pressure,
        )

    def hash_to_basis_points(self, unit_key: str, layer_salt: str) -> tuple[int, str]:
        """Deterministically map (layer_salt, unit_key) via SHA-256 to [0, total_basis_points)."""
        effective_salt = layer_salt.strip() or self.policy.default_salt
        material = f"{effective_salt}|{unit_key}".encode("utf-8")
        digest = hashlib.sha256(material).hexdigest()
        val_64 = int.from_bytes(bytes.fromhex(digest[:16]), byteorder="big", signed=False)
        bps = val_64 % self.policy.total_basis_points
        return bps, digest[:24]

    def route_single(
        self,
        raw_request: Mapping[str, Any] | ShuttleDispatchRequest,
        layer_salts: Mapping[str, str],
    ) -> BucketRoutingResult:
        """Route a single dispatch request across orthogonal layers deterministically."""
        req = raw_request if isinstance(raw_request, ShuttleDispatchRequest) else self.parse_request(raw_request)
        features = self.normalize_features(req)
        layer_bps: dict[str, int] = {}
        layer_digests: dict[str, str] = {}
        for layer_id in sorted(layer_salts):
            bps, prefix_digest = self.hash_to_basis_points(features.unit_key, layer_salts[layer_id])
            layer_bps[layer_id] = bps
            layer_digests[layer_id] = prefix_digest
        return BucketRoutingResult(
            dispatch_id=req.dispatch_id,
            unit_key=features.unit_key,
            corridor_id=req.corridor_id,
            layer_bps=layer_bps,
            layer_digests=layer_digests,
            features=features,
            risk_logits=req.risk_logits,
        )

    def route_batch(
        self,
        raw_requests: Sequence[Mapping[str, Any] | ShuttleDispatchRequest],
        layer_salts: Mapping[str, str],
    ) -> list[BucketRoutingResult]:
        """Route a batch using identical per-item computation to enforce batch invariance."""
        return [self.route_single(item, layer_salts) for item in raw_requests]

    @staticmethod
    def _require_identifier(value: Any, field_name: str) -> str:
        if not isinstance(value, str) or not _ID_RE.match(value.strip()):
            raise RouteRequestValidationError(
                f"Invalid or missing identifier for {field_name}",
                field_name=field_name,
            )
        return value.strip()

    @staticmethod
    def _parse_departure_slot(value: Any) -> str:
        if not isinstance(value, str):
            raise RouteRequestValidationError("departure_slot must be HH:MM string", field_name="departure_slot")
        cleaned = value.strip()
        if not _SLOT_RE.match(cleaned):
            raise RouteRequestValidationError(
                f"Invalid departure_slot {value!r}; expected HH:MM 24h format",
                field_name="departure_slot",
            )
        return cleaned
