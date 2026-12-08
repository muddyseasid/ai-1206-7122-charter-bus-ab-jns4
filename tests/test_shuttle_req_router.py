"""Unit tests for shuttle_req_router module."""

from __future__ import annotations

import unittest

from charter_bus_ab.shuttle_req_router.contracts import RouteRequestValidationError, RouterPolicy
from charter_bus_ab.shuttle_req_router.service import ShuttleReqRouterService


def _sample_request(**overrides):
    base = {
        "dispatch_id": "DSP-001",
        "commuter_id": "EMP-4201",
        "corridor_id": "North_Park",
        "stop_density_per_km": 1.6,
        "tidal_direction": "inbound_morning",
        "vehicle_seats": 45,
        "metro_hub": "m13-xierqi",
        "departure_slot": "08:05",
        "risk_logits": [4.0, 1.0, -1.0],
    }
    base.update(overrides)
    return base


class TestShuttleReqRouter(unittest.TestCase):
    def setUp(self) -> None:
        self.router = ShuttleReqRouterService(RouterPolicy())

    def test_parse_canonicalizes_corridor_and_metro_hub(self) -> None:
        req = self.router.parse_request(_sample_request())
        self.assertEqual(req.corridor_id, "north_park")
        self.assertEqual(req.metro_hub, "M13-XIERQI")
        self.assertEqual(req.vehicle_seats, 45)
        self.assertEqual(req.risk_logits, (4.0, 1.0, -1.0))

    def test_deterministic_salted_sha256_bucketing(self) -> None:
        salts = {"layer_stop_cadence": "salt_a", "layer_coach_sizing": "salt_b"}
        r1 = self.router.route_single(_sample_request(), salts)
        r2 = self.router.route_single(_sample_request(), salts)
        self.assertEqual(r1.layer_bps, r2.layer_bps)
        self.assertEqual(r1.layer_digests, r2.layer_digests)
        for bps in r1.layer_bps.values():
            self.assertGreaterEqual(bps, 0)
            self.assertLess(bps, 10000)

    def test_different_layer_salts_yield_independent_buckets(self) -> None:
        salts = {"layer_a": "salt_alpha_001", "layer_b": "salt_beta_002"}
        res = self.router.route_single(_sample_request(), salts)
        self.assertNotEqual(res.layer_bps["layer_a"], res.layer_bps["layer_b"])
        self.assertNotEqual(res.layer_digests["layer_a"], res.layer_digests["layer_b"])

    def test_batch_invariance_matches_single_routing(self) -> None:
        salts = {"layer_stop_cadence": "salt_a", "layer_coach_sizing": "salt_b"}
        batch = [
            _sample_request(dispatch_id="DSP-1", commuter_id="EMP-101", vehicle_seats=19),
            _sample_request(dispatch_id="DSP-2", commuter_id="EMP-202", vehicle_seats=33, tidal_direction="outbound_evening"),
            _sample_request(dispatch_id="DSP-3", commuter_id="EMP-303", vehicle_seats=53, departure_slot="18:30"),
        ]
        batch_out = self.router.route_batch(batch, salts)
        self.assertEqual(len(batch_out), 3)
        for raw, item in zip(batch, batch_out):
            single = self.router.route_single(raw, salts)
            self.assertEqual(single.layer_bps, item.layer_bps)
            self.assertEqual(single.features, item.features)
            self.assertEqual(single.layer_digests, item.layer_digests)

    def test_rejects_invalid_vehicle_seats_and_negative_density(self) -> None:
        with self.assertRaises(RouteRequestValidationError):
            self.router.parse_request(_sample_request(vehicle_seats=40))
        with self.assertRaises(RouteRequestValidationError):
            self.router.parse_request(_sample_request(stop_density_per_km=-0.5))
        with self.assertRaises(RouteRequestValidationError):
            self.router.parse_request(_sample_request(vehicle_seats=True))

    def test_rejects_bad_departure_slot_and_unknown_direction(self) -> None:
        with self.assertRaises(RouteRequestValidationError):
            self.router.parse_request(_sample_request(departure_slot="25:99"))
        with self.assertRaises(RouteRequestValidationError):
            self.router.parse_request(_sample_request(tidal_direction="midnight_charter"))
        with self.assertRaises(RouteRequestValidationError):
            self.router.parse_request(_sample_request(risk_logits=[1.0, float("nan")]))


if __name__ == "__main__":
    unittest.main()
