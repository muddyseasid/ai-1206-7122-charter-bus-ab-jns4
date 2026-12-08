"""Unit tests for ontime_fault_breaker module."""

from __future__ import annotations

from decimal import Decimal, localcontext
import unittest

from charter_bus_ab.ontime_fault_breaker.contracts import BreakerConfigError, BreakerPhase
from charter_bus_ab.ontime_fault_breaker.service import (
    OntimeFaultBreakerService,
    helmholtz_free_energy,
    shifted_logsumexp,
    shifted_softmax,
)


def _decimal_reference(logits, temp: float):
    with localcontext() as ctx:
        ctx.prec = 60
        t = Decimal(str(temp))
        scaled = [Decimal(str(x)) / t for x in logits]
        m = max(scaled)
        lse = m + sum((v - m).exp() for v in scaled).ln()
        probs = [float((v - lse).exp()) for v in scaled]
        return float(lse), probs


class TestOntimeFaultBreaker(unittest.TestCase):
    def setUp(self) -> None:
        self.breaker = OntimeFaultBreakerService(initial_config_hash="hash_v1")

    def test_extreme_positive_and_negative_logits_match_decimal_reference(self) -> None:
        for logits in (
            [500.0, 498.5, 495.0, 490.0],
            [-500.0, -502.0, -505.0, -510.0],
        ):
            temp = 1.25
            lse = shifted_logsumexp(logits, temperature=temp)
            probs = shifted_softmax(logits, temperature=temp)
            ref_lse, ref_probs = _decimal_reference(logits, temp)

            self.assertLess(abs(lse - ref_lse), 1e-6)
            self.assertAlmostEqual(sum(probs), 1.0, places=9)
            for pf, po in zip(probs, ref_probs):
                self.assertLess(abs(pf - po), 1e-6)

    def test_helmholtz_free_energy_rejects_ood_flat_negative_logits(self) -> None:
        ood_res = self.breaker.assess_ood_tidal_traffic(
            logits=[-6.2, -6.5, -6.8, -7.1],
            stop_density_per_km=1.4,
            departure_minutes=8 * 60,
        )
        self.assertTrue(ood_res.rejected)
        self.assertEqual(ood_res.reason_code, "OOD_TIDAL_SURGE")
        self.assertGreater(ood_res.free_energy, ood_res.free_energy_threshold)

        nominal_res = self.breaker.assess_ood_tidal_traffic(
            logits=[4.4, 1.0, -1.2, -2.5],
            stop_density_per_km=1.4,
            departure_minutes=8 * 60,
        )
        self.assertFalse(nominal_res.rejected)
        self.assertEqual(nominal_res.reason_code, "IN_DISTRIBUTION_NOMINAL")

    def test_ood_rejects_extreme_stop_density_and_deadhead_hours(self) -> None:
        res = self.breaker.assess_ood_tidal_traffic(
            logits=[3.5, 1.0, -1.0],
            stop_density_per_km=9.8,
            departure_minutes=3 * 60 + 10,
        )
        self.assertTrue(res.rejected)
        self.assertEqual(res.reason_code, "OOD_DOMAIN_BOUNDS")
        self.assertGreaterEqual(len(res.anomalies), 2)

    def test_breaker_trips_and_requests_rollback_on_delay_or_miss_spike(self) -> None:
        eval_res = self.breaker.evaluate_breaker(
            total_trips=100,
            delayed_trips=18,
            full_load_missed_trips=12,
            current_phase=BreakerPhase.CLOSED,
        )
        self.assertTrue(eval_res.should_trip)
        self.assertTrue(eval_res.should_rollback)
        self.assertEqual(eval_res.next_phase, BreakerPhase.OPEN_TRIPPED)

    def test_breaker_holds_closed_below_min_trip_samples(self) -> None:
        eval_res = self.breaker.evaluate_breaker(
            total_trips=8,
            delayed_trips=4,
            full_load_missed_trips=3,
            current_phase=BreakerPhase.CLOSED,
        )
        self.assertFalse(eval_res.should_trip)
        self.assertEqual(eval_res.next_phase, BreakerPhase.CLOSED)

    def test_config_hash_cache_invalidation_clears_policy_cache(self) -> None:
        _, hit1 = self.breaker.resolve_policy({"breaker": {"trip_delay_rate": 0.15}}, config_hash="h1")
        _, hit2 = self.breaker.resolve_policy({"breaker": {"trip_delay_rate": 0.15}}, config_hash="h1")
        self.assertFalse(hit1)
        self.assertTrue(hit2)
        evicted = self.breaker.invalidate_cache("h2")
        self.assertEqual(evicted, 1)
        _, hit3 = self.breaker.resolve_policy({"breaker": {"trip_delay_rate": 0.11}}, config_hash="h2")
        self.assertFalse(hit3)

    def test_rejects_invalid_metrics_and_empty_logits(self) -> None:
        with self.assertRaises(BreakerConfigError):
            helmholtz_free_energy([], temperature=1.0)
        with self.assertRaises(BreakerConfigError):
            self.breaker.evaluate_breaker(total_trips=10, delayed_trips=12, full_load_missed_trips=0)


if __name__ == "__main__":
    unittest.main()
