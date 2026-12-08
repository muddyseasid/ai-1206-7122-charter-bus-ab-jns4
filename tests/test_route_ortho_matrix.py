"""Unit tests for route_ortho_matrix module."""

from __future__ import annotations

import unittest

from charter_bus_ab.route_ortho_matrix.contracts import (
    TOTAL_BASIS_POINTS,
    OrthoMatrixError,
    WindowConflictError,
)
from charter_bus_ab.route_ortho_matrix.service import (
    RouteOrthoMatrixService,
    allocate_basis_points_largest_remainder,
    parse_utc_timestamp,
)


class TestRouteOrthoMatrix(unittest.TestCase):
    def setUp(self) -> None:
        self.matrix = RouteOrthoMatrixService(initial_config_hash="cfg_v1")

    def test_largest_remainder_conserves_exact_10000_bps(self) -> None:
        slices = allocate_basis_points_largest_remainder(
            [("control", 1.0), ("treat_a", 1.0), ("treat_b", 1.0)]
        )
        self.assertEqual(sum(s.bps_allocation for s in slices), TOTAL_BASIS_POINTS)
        self.assertEqual(slices[0].bps_start, 0)
        self.assertEqual(slices[-1].bps_end, TOTAL_BASIS_POINTS)
        for i in range(len(slices) - 1):
            self.assertEqual(slices[i].bps_end, slices[i + 1].bps_start)

    def test_utc_normalization_and_strict_half_open_boundaries(self) -> None:
        t_plus8 = parse_utc_timestamp("2026-06-15T08:00:00+08:00")
        t_utc = parse_utc_timestamp("2026-06-15T00:00:00Z")
        self.assertEqual(t_plus8, t_utc)

        layer = {
            "layer_id": "layer_morning",
            "salt": "s1",
            "experiments": [
                {
                    "experiment_id": "exp_slot_a",
                    "mutex_domain": "north_park",
                    "priority": 100,
                    "specificity": 10,
                    "start_utc": "2026-06-15T07:00:00+08:00",
                    "end_utc": "2026-06-15T08:00:00+08:00",
                    "corridor_tags": ["north_park"],
                    "variants": [{"name": "ctrl", "weight": 0.5}, {"name": "treat", "weight": 0.5}],
                },
                {
                    "experiment_id": "exp_slot_b",
                    "mutex_domain": "north_park",
                    "priority": 100,
                    "specificity": 10,
                    "start_utc": "2026-06-15T00:00:00Z",
                    "end_utc": "2026-06-15T01:00:00Z",
                    "corridor_tags": ["north_park"],
                    "variants": [{"name": "ctrl_b", "weight": 0.5}, {"name": "treat_b", "weight": 0.5}],
                },
            ],
        }
        # Adjacent half-open windows [23:00Z, 00:00Z) and [00:00Z, 01:00Z) do NOT conflict.
        dec_at_boundary = self.matrix.assign_layer(
            layer, bps=100, corridor_id="north_park", at_utc="2026-06-15T00:00:00Z", strict_overlap=True
        )
        self.assertEqual(dec_at_boundary.experiment_id, "exp_slot_b")
        dec_at_end = self.matrix.assign_layer(
            layer, bps=100, corridor_id="north_park", at_utc="2026-06-15T01:00:00Z", strict_overlap=True
        )
        self.assertIsNone(dec_at_end.experiment_id)

    def test_same_domain_overlapping_windows_detected_and_strict_rejected(self) -> None:
        overlapping_layer = {
            "layer_id": "layer_overlap",
            "salt": "s_ov",
            "experiments": [
                {
                    "experiment_id": "exp_1",
                    "mutex_domain": "north_park",
                    "priority": 50,
                    "specificity": 5,
                    "start_utc": "2026-06-15T07:00:00+08:00",
                    "end_utc": "2026-06-15T09:00:00+08:00",
                    "variants": [{"name": "a", "weight": 1.0}],
                },
                {
                    "experiment_id": "exp_2",
                    "mutex_domain": "north_park",
                    "priority": 90,
                    "specificity": 5,
                    "start_utc": "2026-06-15T00:30:00Z",
                    "end_utc": "2026-06-15T02:00:00Z",
                    "variants": [{"name": "b", "weight": 1.0}],
                },
            ],
        }
        with self.assertRaises(WindowConflictError) as ctx:
            self.matrix.compile_layer(overlapping_layer, strict_overlap=True)
        self.assertEqual(len(ctx.exception.conflicts), 1)
        self.assertEqual(ctx.exception.conflicts[0].mutex_domain, "north_park")

    def test_priority_arbitration_is_order_independent(self) -> None:
        exp_low = {
            "experiment_id": "exp_low",
            "mutex_domain": "dom_a",
            "priority": 50,
            "specificity": 100,
            "start_utc": "2026-06-15T00:00:00Z",
            "end_utc": "2026-06-15T05:00:00Z",
            "corridor_tags": ["north_park"],
            "variants": [{"name": "low_var", "weight": 1.0}],
        }
        exp_high_a = {
            "experiment_id": "exp_alpha",
            "mutex_domain": "dom_b",
            "priority": 120,
            "specificity": 10,
            "start_utc": "2026-06-15T00:00:00Z",
            "end_utc": "2026-06-15T05:00:00Z",
            "corridor_tags": ["north_park"],
            "variants": [{"name": "alpha_var", "weight": 1.0}],
        }
        exp_high_b = {
            "experiment_id": "exp_beta",
            "mutex_domain": "dom_c",
            "priority": 120,
            "specificity": 25,
            "start_utc": "2026-06-15T00:00:00Z",
            "end_utc": "2026-06-15T05:00:00Z",
            "corridor_tags": ["north_park"],
            "variants": [{"name": "beta_var", "weight": 1.0}],
        }
        layer_fwd = {"layer_id": "l1", "salt": "s", "experiments": [exp_low, exp_high_a, exp_high_b]}
        layer_rev = {"layer_id": "l1", "salt": "s", "experiments": [exp_high_b, exp_high_a, exp_low]}

        d_fwd = self.matrix.assign_layer(layer_fwd, bps=500, corridor_id="north_park", at_utc="2026-06-15T01:00:00Z")
        d_rev = self.matrix.assign_layer(layer_rev, bps=500, corridor_id="north_park", at_utc="2026-06-15T01:00:00Z")
        self.assertEqual(d_fwd.experiment_id, "exp_beta")
        self.assertEqual(d_rev.experiment_id, "exp_beta")
        self.assertEqual(d_fwd.matched_candidates, d_rev.matched_candidates)

    def test_config_hash_cache_hits_and_invalidation(self) -> None:
        layer = {
            "layer_id": "l_cache",
            "salt": "s",
            "experiments": [
                {
                    "experiment_id": "exp_c",
                    "mutex_domain": "d",
                    "priority": 10,
                    "specificity": 1,
                    "start_utc": "2026-06-15T00:00:00Z",
                    "end_utc": "2026-06-16T00:00:00Z",
                    "variants": [{"name": "v1", "weight": 1.0}],
                }
            ],
        }
        d1 = self.matrix.assign_layer(layer, bps=10, corridor_id="north_park", at_utc="2026-06-15T01:00:00Z", config_hash="h1")
        d2 = self.matrix.assign_layer(layer, bps=10, corridor_id="north_park", at_utc="2026-06-15T01:00:00Z", config_hash="h1")
        self.assertFalse(d1.cache_hit)
        self.assertTrue(d2.cache_hit)
        evicted = self.matrix.invalidate_cache("h2")
        self.assertEqual(evicted, 1)
        d3 = self.matrix.assign_layer(layer, bps=10, corridor_id="north_park", at_utc="2026-06-15T01:00:00Z", config_hash="h2")
        self.assertFalse(d3.cache_hit)

    def test_rejects_naive_timestamps_and_zero_weights(self) -> None:
        with self.assertRaises(OrthoMatrixError):
            parse_utc_timestamp("2026-06-15T08:00:00")
        with self.assertRaises(OrthoMatrixError):
            allocate_basis_points_largest_remainder([("a", 0.0), ("b", 0.0)])


if __name__ == "__main__":
    unittest.main()
