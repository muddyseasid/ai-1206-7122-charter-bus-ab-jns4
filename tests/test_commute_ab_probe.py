"""Unit tests for commute_ab_probe module."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from charter_bus_ab.commute_ab_probe.service import (
    CommuteAbProbeService,
    decimal_logsumexp_oracle,
    decimal_softmax_oracle,
)


def _load_sample_bundle():
    root = Path(__file__).resolve().parents[1]
    policy = json.loads((root / "configs" / "charter_ab_policy.json").read_text(encoding="utf-8"))
    seed = json.loads((root / "configs" / "shuttle_layer_seed.json").read_text(encoding="utf-8"))
    reqs = json.loads((root / "sample_data" / "shuttle_ab_requests.json").read_text(encoding="utf-8"))
    oos = json.loads((root / "sample_data" / "commute_oos_cases.json").read_text(encoding="utf-8"))
    return policy, seed["layers"], reqs, oos


class TestCommuteAbProbe(unittest.TestCase):
    def setUp(self) -> None:
        self.probe = CommuteAbProbeService()
        self.policy, self.layers, self.reqs_doc, self.oos_doc = _load_sample_bundle()

    def test_batch_and_permutation_invariance_probe_passes(self) -> None:
        res = self.probe.verify_batch_invariance(
            requests=self.reqs_doc["requests"],
            layers=self.layers,
            at_utc=self.reqs_doc["timestamp_utc"],
        )
        self.assertTrue(res.passed, msg=res.detail)
        self.assertEqual(res.metrics["mismatches"], 0)

    def test_bps_conservation_probe_passes(self) -> None:
        res = self.probe.verify_bps_conservation(self.layers)
        self.assertTrue(res.passed, msg=res.detail)
        self.assertEqual(res.metrics["violations"], 0)

    def test_ood_and_decimal_extreme_logit_probe_passes(self) -> None:
        res = self.probe.verify_ood_and_extreme_logits(
            ood_cases=self.oos_doc["ood_tidal_cases"],
            extreme_cases=self.oos_doc["extreme_logit_cases"],
            policy_dict=self.policy,
        )
        self.assertTrue(res.passed, msg=res.detail)
        self.assertEqual(res.metrics["ood_mismatches"], 0)
        self.assertLess(res.metrics["max_decimal_abs_err"], 1e-6)

    def test_empty_and_zero_delay_guardrail_probe_passes(self) -> None:
        res = self.probe.verify_empty_and_zero_delay_guardrails(
            bucket_cases=self.oos_doc["bucket_edge_cases"]
        )
        self.assertTrue(res.passed, msg=res.detail)

    def test_full_probe_suite_executes_all_four_checks(self) -> None:
        suite = self.probe.run_probe_suite(
            requests=self.reqs_doc["requests"],
            layers=self.layers,
            at_utc=self.reqs_doc["timestamp_utc"],
            oos_payload=self.oos_doc,
            policy_dict=self.policy,
        )
        self.assertTrue(suite.all_passed)
        self.assertEqual(suite.total_checks, 4)
        self.assertEqual(suite.failed_checks, 0)

    def test_decimal_oracles_handle_500_magnitude_logits(self) -> None:
        lse = decimal_logsumexp_oracle([500.0, 498.0], temperature=1.0)
        probs = decimal_softmax_oracle([-500.0, -502.0], temperature=1.0)
        self.assertGreater(float(lse), 500.0)
        self.assertAlmostEqual(sum(float(p) for p in probs), 1.0, places=10)


if __name__ == "__main__":
    unittest.main()
