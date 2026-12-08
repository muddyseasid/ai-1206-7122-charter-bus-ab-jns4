"""Unit tests for srm_delay_watchdog module."""

from __future__ import annotations

import math
import unittest

from charter_bus_ab.srm_delay_watchdog.contracts import WatchdogInputError
from charter_bus_ab.srm_delay_watchdog.service import (
    SrmDelayWatchdogService,
    WelfordOnlineTracker,
    regularized_upper_gamma,
)


class TestSrmDelayWatchdog(unittest.TestCase):
    def setUp(self) -> None:
        self.watchdog = SrmDelayWatchdogService(default_alpha=0.001)

    def test_incomplete_gamma_matches_erfc_for_df1(self) -> None:
        for chi2 in (0.5, 2.0, 6.6348966, 15.0):
            p_gamma = regularized_upper_gamma(0.5, chi2 / 2.0)
            p_erfc = math.erfc(math.sqrt(chi2 / 2.0))
            self.assertAlmostEqual(p_gamma, p_erfc, places=11)

    def test_srm_detects_imbalanced_traffic_split(self) -> None:
        res = self.watchdog.evaluate_srm(
            observed_counts={"control": 620, "treat_a": 230, "treat_b": 150},
            expected_bps={"control": 4000, "treat_a": 3500, "treat_b": 2500},
        )
        self.assertTrue(res.srm_detected)
        self.assertEqual(res.status, "SRM_ALERT")
        self.assertLess(res.p_value, 0.001)

    def test_srm_passes_balanced_split_and_handles_empty_counts(self) -> None:
        ok_res = self.watchdog.evaluate_srm(
            observed_counts={"control": 504, "treat": 496},
            expected_bps={"control": 5000, "treat": 5000},
        )
        self.assertFalse(ok_res.srm_detected)
        self.assertEqual(ok_res.status, "SRM_OK")

        empty_res = self.watchdog.evaluate_srm(
            observed_counts={"control": 0, "treat": 0},
            expected_bps={"control": 5000, "treat": 5000},
        )
        self.assertFalse(empty_res.srm_detected)
        self.assertEqual(empty_res.status, "EMPTY_OBSERVATIONS")

    def test_welford_avoids_negative_variance_on_large_constant_offset(self) -> None:
        offset = 1_000_000_000.0
        deltas = [0.001, 0.003, 0.002, 0.005, 0.004, 0.002, 0.006, 0.001]
        stream = [offset + d for d in deltas]

        tracker = WelfordOnlineTracker()
        tracker.update_many(stream)
        summary = tracker.summarize()

        ref_mean = sum(deltas) / len(deltas)
        ref_var = sum((d - ref_mean) ** 2 for d in deltas) / (len(deltas) - 1)

        self.assertGreaterEqual(summary.sample_variance, 0.0)
        self.assertAlmostEqual(summary.sample_variance, ref_var, delta=1e-7)

    def test_zero_variance_stream_skips_z_score_division_safely(self) -> None:
        tracker = WelfordOnlineTracker()
        tracker.update_many([0.05, 0.05, 0.05, 0.05, 0.05])
        summary = tracker.summarize()
        self.assertEqual(summary.variance_status, "ZERO_VARIANCE")
        self.assertEqual(summary.sample_variance, 0.0)

        z_val, z_status = self.watchdog.compute_z_score_safe(summary, baseline_mean=0.04)
        self.assertEqual(z_val, 0.0)
        self.assertEqual(z_status, "ZERO_VARIANCE_SAFE_SKIP")

    def test_parallel_welford_merge_matches_single_pass(self) -> None:
        left_vals = [0.02, 0.08, 0.05, 0.11]
        right_vals = [0.04, 0.09, 0.03, 0.07, 0.12]
        t_left = WelfordOnlineTracker()
        t_left.update_many(left_vals)
        t_right = WelfordOnlineTracker()
        t_right.update_many(right_vals)
        merged = t_left.merge(t_right).summarize()

        full = WelfordOnlineTracker()
        full.update_many(left_vals + right_vals)
        direct = full.summarize()

        self.assertEqual(merged.count, direct.count)
        self.assertAlmostEqual(merged.mean, direct.mean, places=12)
        self.assertAlmostEqual(merged.sample_variance, direct.sample_variance, places=12)

    def test_rejects_invalid_srm_or_nonfinite_delay_inputs(self) -> None:
        with self.assertRaises(WatchdogInputError):
            self.watchdog.evaluate_srm({"a": 10}, {"a": 10000})
        with self.assertRaises(WatchdogInputError):
            self.watchdog.summarize_delay_stream([0.1, float("inf")])


if __name__ == "__main__":
    unittest.main()
