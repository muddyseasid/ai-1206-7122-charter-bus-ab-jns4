"""Unit tests for bus_exp_registry module."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest

from charter_bus_ab.bus_exp_registry.contracts import RegistryValidationError, StaleVersionError
from charter_bus_ab.bus_exp_registry.service import BusExpRegistryService
from charter_bus_ab.bus_wal_db import BusWalDatabase
from charter_bus_ab.ontime_fault_breaker.contracts import BreakerPhase
from charter_bus_ab.ontime_fault_breaker.service import OntimeFaultBreakerService
from charter_bus_ab.route_ortho_matrix.contracts import WindowConflictError
from charter_bus_ab.route_ortho_matrix.service import RouteOrthoMatrixService
from charter_bus_ab.shuttle_ab_ledger.service import ShuttleAbLedgerService


def _load_seed_configs():
    root = Path(__file__).resolve().parents[1]
    policy = json.loads((root / "configs" / "charter_ab_policy.json").read_text(encoding="utf-8"))
    seed = json.loads((root / "configs" / "shuttle_layer_seed.json").read_text(encoding="utf-8"))
    return policy, seed["layers"]


class TestBusExpRegistry(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = BusWalDatabase(Path(self._tmp.name) / "registry.sqlite")
        self.matrix = RouteOrthoMatrixService()
        self.breaker = OntimeFaultBreakerService()
        self.ledger = ShuttleAbLedgerService(self.db)
        self.registry = BusExpRegistryService(
            db=self.db,
            ortho_matrix=self.matrix,
            fault_breaker=self.breaker,
            ab_ledger=self.ledger,
        )
        self.policy, self.layers = _load_seed_configs()
        self.init_state = self.registry.ensure_seeded(self.policy, self.layers)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_seed_is_idempotent_and_uses_wal_mode(self) -> None:
        second = self.registry.ensure_seeded(self.policy, self.layers)
        self.assertEqual(second.version, 1)
        self.assertEqual(second.config_hash, self.init_state.config_hash)
        with self.db.read_only() as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(str(mode).lower(), "wal")

    def test_optimistic_lock_rejects_stale_expected_version(self) -> None:
        receipt = self.registry.publish(
            expected_version=1,
            policy=self.policy,
            layers=self.layers,
            reason="v2_rollout",
        )
        self.assertEqual(receipt.state.version, 2)
        with self.assertRaises(StaleVersionError) as ctx:
            self.registry.publish(
                expected_version=1,
                policy=self.policy,
                layers=self.layers,
                reason="stale_write",
            )
        self.assertEqual(ctx.exception.expected_version, 1)
        self.assertEqual(ctx.exception.actual_version, 2)

    def test_concurrent_publish_allows_only_one_winner(self) -> None:
        outcomes: list[str] = []
        barrier = threading.Barrier(2)

        def worker(tag: str) -> None:
            barrier.wait()
            try:
                self.registry.publish(
                    expected_version=1,
                    policy=self.policy,
                    layers=self.layers,
                    operator=tag,
                    reason=f"race_{tag}",
                )
                outcomes.append("committed")
            except StaleVersionError:
                outcomes.append("stale_rejected")

        t1 = threading.Thread(target=worker, args=("w1",))
        t2 = threading.Thread(target=worker, args=("w2",))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        self.assertEqual(sorted(outcomes), ["committed", "stale_rejected"])

    def test_publish_broadcasts_invalidation_to_three_downstream_modules(self) -> None:
        h1 = self.init_state.config_hash
        # Populate caches in all three downstream modules under v1 config_hash.
        self.matrix.assign_layer(
            self.layers[0], bps=100, corridor_id="north_park", at_utc="2026-06-15T01:00:00Z", config_hash=h1
        )
        self.breaker.resolve_policy(self.policy, config_hash=h1)
        self.ledger.get_snapshot(config_hash=h1)

        self.assertEqual(self.matrix.cache_stats().cached_entries, 1)
        self.assertEqual(self.breaker.cache_stats().cached_policies, 1)
        self.assertEqual(self.ledger.cache_stats().cached_snapshots, 1)

        updated_policy = dict(self.policy)
        updated_policy["breaker"] = dict(self.policy["breaker"])
        updated_policy["breaker"]["trip_delay_rate"] = 0.12

        receipt = self.registry.publish(
            expected_version=1,
            policy=updated_policy,
            layers=self.layers,
            reason="tighten_delay_guardrail",
        )
        h2 = receipt.new_config_hash
        self.assertNotEqual(h1, h2)
        self.assertEqual(receipt.evicted_by_module["route_ortho_matrix"], 1)
        self.assertEqual(receipt.evicted_by_module["ontime_fault_breaker"], 1)
        self.assertEqual(receipt.evicted_by_module["shuttle_ab_ledger"], 1)
        self.assertEqual(self.matrix.config_hash, h2)
        self.assertEqual(self.breaker.config_hash, h2)
        self.assertEqual(self.ledger.config_hash, h2)

    def test_trip_and_rollback_restore_prior_config_with_monotonic_version(self) -> None:
        v2_policy = dict(self.policy)
        v2_policy["breaker"] = dict(self.policy["breaker"])
        v2_policy["breaker"]["trip_delay_rate"] = 0.22
        r2 = self.registry.publish(expected_version=1, policy=v2_policy, layers=self.layers, reason="v2")
        r3 = self.registry.trip_breaker(expected_version=r2.state.version, reason="delay_spike")
        self.assertEqual(r3.state.breaker_state, BreakerPhase.OPEN_TRIPPED.value)
        r4 = self.registry.rollback(expected_version=r3.state.version, target_version=1, reason="restore_v1")
        self.assertEqual(r4.state.version, 4)
        self.assertEqual(r4.state.breaker_state, BreakerPhase.ROLLED_BACK.value)
        self.assertEqual(r4.state.policy["breaker"]["trip_delay_rate"], self.policy["breaker"]["trip_delay_rate"])

    def test_publish_rejects_overlapping_windows_and_invalid_rollback(self) -> None:
        bad_layers = [
            {
                "layer_id": "bad_layer",
                "salt": "s",
                "experiments": [
                    {
                        "experiment_id": "e1",
                        "mutex_domain": "dom",
                        "priority": 10,
                        "specificity": 1,
                        "start_utc": "2026-06-15T00:00:00Z",
                        "end_utc": "2026-06-15T04:00:00Z",
                        "variants": [{"name": "a", "weight": 1.0}],
                    },
                    {
                        "experiment_id": "e2",
                        "mutex_domain": "dom",
                        "priority": 20,
                        "specificity": 1,
                        "start_utc": "2026-06-15T02:00:00Z",
                        "end_utc": "2026-06-15T06:00:00Z",
                        "variants": [{"name": "b", "weight": 1.0}],
                    },
                ],
            }
        ]
        with self.assertRaises(WindowConflictError):
            self.registry.publish(expected_version=1, layers=bad_layers, strict_overlap=True)
        with self.assertRaises(RegistryValidationError):
            self.registry.rollback(expected_version=1, target_version=1)


if __name__ == "__main__":
    unittest.main()
