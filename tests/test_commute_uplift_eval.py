"""Unit tests for commute_uplift_eval module."""

from __future__ import annotations

import unittest

from charter_bus_ab.commute_uplift_eval.contracts import BucketStatus, UpliftEvalError
from charter_bus_ab.commute_uplift_eval.service import (
    CommuteUpliftEvalService,
    newcombe_difference_ci,
    wilson_score_interval,
)


class TestCommuteUpliftEval(unittest.TestCase):
    def setUp(self) -> None:
        self.eval_svc = CommuteUpliftEvalService()

    def test_wilson_and_newcombe_intervals_within_bounds(self) -> None:
        lo, hi = wilson_score_interval(45, 50)
        self.assertGreater(lo, 0.75)
        self.assertLess(hi, 0.98)
        d_lo, d_hi = newcombe_difference_ci(48, 50, 35, 50)
        self.assertGreater(d_lo, 0.0)
        self.assertLessEqual(d_hi, 1.0)

    def test_empty_bucket_isolated_without_zero_division(self) -> None:
        rep = self.eval_svc.evaluate_buckets(
            {
                "control": {"total_trips": 50, "ontime_trips": 45, "occupied_seats": 1600, "total_seats": 2250},
                "treat_empty": {"total_trips": 0, "ontime_trips": 0, "occupied_seats": 0, "total_seats": 0},
            }
        )
        self.assertEqual(rep.skipped_empty_buckets, ("treat_empty",))
        empty_sum = rep.buckets["treat_empty"]
        self.assertEqual(empty_sum.status, BucketStatus.EMPTY_BUCKET)
        self.assertIsNone(empty_sum.ontime_rate)
        self.assertIsNone(empty_sum.delay_rate)
        self.assertTrue(all(c.status == "SKIPPED_EMPTY_BUCKET" for c in rep.comparisons))

    def test_zero_delay_bucket_remains_valid_with_non_degenerate_ci(self) -> None:
        rep = self.eval_svc.evaluate_buckets(
            {
                "control": {"total_trips": 50, "ontime_trips": 40, "occupied_seats": 1500, "total_seats": 2250},
                "treat_perfect": {"total_trips": 50, "ontime_trips": 50, "occupied_seats": 1900, "total_seats": 2250},
            }
        )
        self.assertEqual(rep.zero_delay_buckets, ("treat_perfect",))
        z_sum = rep.buckets["treat_perfect"]
        self.assertEqual(z_sum.status, BucketStatus.ZERO_DELAY_BUCKET)
        self.assertEqual(z_sum.delay_rate, 0.0)
        self.assertEqual(z_sum.ontime_rate, 1.0)
        self.assertIsNotNone(z_sum.delay_ci)
        self.assertGreater(z_sum.delay_ci[1], 0.0)

    def test_zero_baseline_rate_guards_relative_uplift_division(self) -> None:
        rep = self.eval_svc.evaluate_buckets(
            {
                "control": {"total_trips": 40, "ontime_trips": 40, "occupied_seats": 1400, "total_seats": 1800},
                "treat": {"total_trips": 40, "ontime_trips": 36, "occupied_seats": 1450, "total_seats": 1800},
            }
        )
        delay_cmp = [c for c in rep.comparisons if c.metric_name == "delay_rate"][0]
        self.assertEqual(delay_cmp.status, "UNDEFINED_RELATIVE_ZERO_BASELINE")
        self.assertIsNone(delay_cmp.relative_uplift)
        self.assertAlmostEqual(delay_cmp.absolute_diff, 0.1, places=6)

    def test_positive_uplift_marks_statistical_significance(self) -> None:
        rep = self.eval_svc.evaluate_buckets(
            {
                "control": {"total_trips": 200, "ontime_trips": 150, "occupied_seats": 5400, "total_seats": 9000},
                "treat": {"total_trips": 200, "ontime_trips": 186, "occupied_seats": 7200, "total_seats": 9000},
            }
        )
        ontime_cmp = [c for c in rep.comparisons if c.metric_name == "ontime_rate"][0]
        self.assertTrue(ontime_cmp.statistically_significant)
        self.assertGreater(ontime_cmp.relative_uplift, 0.2)

    def test_rejects_inconsistent_counts_and_missing_control(self) -> None:
        with self.assertRaises(UpliftEvalError):
            self.eval_svc.evaluate_buckets(
                {"treat": {"total_trips": 10, "ontime_trips": 10, "occupied_seats": 100, "total_seats": 200}},
                control_bucket="control",
            )
        with self.assertRaises(UpliftEvalError):
            self.eval_svc.parse_observation(
                "bad", {"total_trips": 10, "ontime_trips": 12, "occupied_seats": 10, "total_seats": 20}
            )


if __name__ == "__main__":
    unittest.main()
