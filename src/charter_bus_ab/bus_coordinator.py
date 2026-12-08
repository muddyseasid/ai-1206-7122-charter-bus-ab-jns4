"""Top-level orchestrator wiring all 8 charter bus A/B modules into cohesive workflows."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from charter_bus_ab.bus_exp_registry.contracts import (
    ExperimentStateSnapshot,
    InvalidationBroadcastReceipt,
)
from charter_bus_ab.bus_exp_registry.service import BusExpRegistryService
from charter_bus_ab.bus_wal_db import BusWalDatabase
from charter_bus_ab.commute_ab_probe.contracts import ProbeSuiteReport
from charter_bus_ab.commute_ab_probe.service import CommuteAbProbeService
from charter_bus_ab.commute_uplift_eval.contracts import UpliftEvaluationReport
from charter_bus_ab.commute_uplift_eval.service import CommuteUpliftEvalService
from charter_bus_ab.ontime_fault_breaker.contracts import BreakerEvaluation, BreakerPhase
from charter_bus_ab.ontime_fault_breaker.service import OntimeFaultBreakerService
from charter_bus_ab.route_ortho_matrix.service import RouteOrthoMatrixService
from charter_bus_ab.shuttle_ab_ledger.contracts import LedgerRecord
from charter_bus_ab.shuttle_ab_ledger.service import ShuttleAbLedgerService
from charter_bus_ab.shuttle_req_router.service import ShuttleReqRouterService
from charter_bus_ab.srm_delay_watchdog.contracts import GuardrailWatchdogReport
from charter_bus_ab.srm_delay_watchdog.service import SrmDelayWatchdogService


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def load_json_file(path: str | Path) -> dict[str, Any]:
    """Load UTF-8 JSON object from disk."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return raw


class CharterBusCoordinator:
    """Coordinates routing, orthogonal matrix, watchdog, breaker, registry, ledger, and probes."""

    def __init__(
        self,
        db_path: str | Path = "/tmp/charter_bus_ab.sqlite",
        policy_path: str | Path = "configs/charter_ab_policy.json",
        seed_path: str | Path = "configs/shuttle_layer_seed.json",
    ) -> None:
        self.db = BusWalDatabase(db_path)
        self.policy_path = Path(policy_path)
        self.seed_path = Path(seed_path)

        default_policy = load_json_file(self.policy_path)
        seed_doc = load_json_file(self.seed_path)
        default_layers = seed_doc.get("layers", [])

        self.router = ShuttleReqRouterService.from_policy_dict(default_policy)
        self.matrix = RouteOrthoMatrixService()
        self.watchdog = SrmDelayWatchdogService(
            default_alpha=float(default_policy.get("srm_alpha", 0.001))
        )
        self.breaker = OntimeFaultBreakerService()
        self.uplift = CommuteUpliftEvalService(
            confidence_z=float(default_policy.get("uplift", {}).get("confidence_z", 1.959963984540054))
        )
        self.ledger = ShuttleAbLedgerService(self.db)
        self.registry = BusExpRegistryService(
            db=self.db,
            ortho_matrix=self.matrix,
            fault_breaker=self.breaker,
            ab_ledger=self.ledger,
        )
        self.probe = CommuteAbProbeService(
            router=self.router,
            matrix=self.matrix,
            breaker=self.breaker,
            uplift=self.uplift,
        )
        self.registry.ensure_seeded(default_policy=default_policy, default_layers=default_layers)

    def get_state(self) -> dict[str, Any]:
        """Return active experiment snapshot alongside downstream module cache telemetry."""
        state = self.registry.get_state()
        return {
            "state": state.to_dict(),
            "caches": {
                "route_ortho_matrix": self.matrix.cache_stats().to_dict(),
                "ontime_fault_breaker": self.breaker.cache_stats().to_dict(),
                "shuttle_ab_ledger": self.ledger.cache_stats().to_dict(),
            },
        }

    def assign_requests(
        self,
        raw_requests: Sequence[Mapping[str, Any]],
        at_utc: str | None = None,
        actor: str = "dispatch_api",
        strict_overlap: bool = True,
        record_ledger: bool = True,
    ) -> dict[str, Any]:
        """Route one or more shuttle dispatch requests through orthogonal layers and OOD gate."""
        state: ExperimentStateSnapshot = self.registry.get_state()
        effective_utc = at_utc or _utc_now_iso()
        layer_salts = {
            str(layer["layer_id"]): str(layer.get("salt", layer["layer_id"]))
            for layer in state.layers
        }
        routed_batch = self.router.route_batch(raw_requests, layer_salts=layer_salts)

        assignments: list[dict[str, Any]] = []
        breaker_open = state.breaker_state in {
            BreakerPhase.OPEN_TRIPPED.value,
            BreakerPhase.ROLLED_BACK.value,
        }
        for item in routed_batch:
            feat = item.features
            ood = self.breaker.assess_ood_tidal_traffic(
                logits=item.risk_logits,
                stop_density_per_km=None if feat is None else float(feat.capacity_pressure_index) * 0.0 + self._extract_density(raw_requests, item.dispatch_id),
                departure_minutes=None if feat is None else feat.departure_minutes,
                policy_dict=state.policy,
                config_hash=state.config_hash,
            )
            if breaker_open:
                layer_decisions = []
                assignment_mode = "BREAKER_FALLBACK_BASELINE"
            elif ood.rejected:
                layer_decisions = []
                assignment_mode = "OOD_SAFE_BASELINE"
            else:
                decisions = self.matrix.assign_all_layers(
                    layers=state.layers,
                    layer_bps=item.layer_bps,
                    corridor_id=item.corridor_id,
                    at_utc=effective_utc,
                    config_hash=state.config_hash,
                    strict_overlap=strict_overlap,
                )
                layer_decisions = [d.to_dict() for d in decisions]
                assignment_mode = "ORTHOGONAL_ASSIGNED"

            record_payload = {
                "dispatch_id": item.dispatch_id,
                "unit_key": item.unit_key,
                "corridor_id": item.corridor_id,
                "assignment_mode": assignment_mode,
                "ood": ood.to_dict(),
                "layer_bps": item.layer_bps,
                "decisions": layer_decisions,
            }
            if record_ledger:
                receipt = self.ledger.append_receipt(
                    event_type="ASSIGN",
                    config_hash=state.config_hash,
                    payload=record_payload,
                    actor=actor,
                )
                record_payload["ledger_seq"] = receipt.seq
                record_payload["ledger_hash"] = receipt.entry_hash
            assignments.append(record_payload)

        return {
            "version": state.version,
            "config_hash": state.config_hash,
            "breaker_state": state.breaker_state,
            "at_utc": effective_utc,
            "count": len(assignments),
            "assignments": assignments,
        }

    def evaluate_guardrail(
        self,
        observed_counts: Mapping[str, int],
        expected_bps: Mapping[str, int | float],
        delay_observations: Sequence[float],
        total_trips: int,
        delayed_trips: int,
        full_load_missed_trips: int,
        baseline_delay_mean: float = 0.0,
        risk_logits: Sequence[float] | None = None,
        alpha: float | None = None,
        record_ledger: bool = True,
    ) -> dict[str, Any]:
        """Evaluate SRM chi-square, Welford delay variance, and fault-breaker thresholds."""
        state = self.registry.get_state()
        watchdog_report: GuardrailWatchdogReport = self.watchdog.evaluate_guardrail(
            observed_counts=observed_counts,
            expected_bps=expected_bps,
            delay_observations=delay_observations,
            baseline_delay_mean=baseline_delay_mean,
            alpha=alpha,
        )
        breaker_eval: BreakerEvaluation = self.breaker.evaluate_breaker(
            total_trips=total_trips,
            delayed_trips=delayed_trips,
            full_load_missed_trips=full_load_missed_trips,
            current_phase=state.breaker_state,
            risk_logits=risk_logits,
            policy_dict=state.policy,
            config_hash=state.config_hash,
        )
        result = {
            "version": state.version,
            "config_hash": state.config_hash,
            "watchdog": watchdog_report.to_dict(),
            "breaker": breaker_eval.to_dict(),
        }
        if record_ledger:
            rec = self.ledger.append_receipt(
                event_type="GUARDRAIL",
                config_hash=state.config_hash,
                payload=result,
                actor="guardrail_watchdog",
            )
            result["ledger_seq"] = rec.seq
        return result

    def trip_and_maybe_rollback(
        self,
        expected_version: int,
        total_trips: int,
        delayed_trips: int,
        full_load_missed_trips: int,
        risk_logits: Sequence[float] | None = None,
        auto_rollback: bool = True,
        operator: str = "ontime_fault_breaker",
        reason: str = "morning_peak_delay_threshold_breached",
    ) -> dict[str, Any]:
        """Evaluate fault condition, trip the breaker under optimistic lock, and optionally roll back."""
        state = self.registry.get_state()
        evaluation = self.breaker.evaluate_breaker(
            total_trips=total_trips,
            delayed_trips=delayed_trips,
            full_load_missed_trips=full_load_missed_trips,
            current_phase=state.breaker_state,
            risk_logits=risk_logits,
            policy_dict=state.policy,
            config_hash=state.config_hash,
        )
        if not evaluation.should_trip:
            return {
                "tripped": False,
                "rolled_back": False,
                "evaluation": evaluation.to_dict(),
                "state": state.to_dict(),
            }

        trip_receipt: InvalidationBroadcastReceipt = self.registry.trip_breaker(
            expected_version=expected_version,
            reason=reason,
            operator=operator,
            target_phase=BreakerPhase.OPEN_TRIPPED,
        )
        trip_ledger = self.ledger.append_receipt(
            event_type="TRIP",
            config_hash=trip_receipt.new_config_hash,
            payload={
                "reason": reason,
                "evaluation": evaluation.to_dict(),
                "evicted": trip_receipt.evicted_by_module,
            },
            actor=operator,
        )

        rollback_receipt: InvalidationBroadcastReceipt | None = None
        rollback_ledger: LedgerRecord | None = None
        if auto_rollback and trip_receipt.state.version >= 2:
            rollback_target = max(1, expected_version - 1) if expected_version > 1 else 1
            rollback_receipt = self.registry.rollback(
                expected_version=trip_receipt.state.version,
                target_version=rollback_target,
                reason=f"auto_rollback: {reason}",
                operator=operator,
            )
            rollback_ledger = self.ledger.append_receipt(
                event_type="ROLLBACK",
                config_hash=rollback_receipt.new_config_hash,
                payload={
                    "target_version": rollback_target,
                    "reason": reason,
                    "evicted": rollback_receipt.evicted_by_module,
                },
                actor=operator,
            )

        final_receipt = rollback_receipt or trip_receipt
        return {
            "tripped": True,
            "rolled_back": rollback_receipt is not None,
            "evaluation": evaluation.to_dict(),
            "trip_ledger_seq": trip_ledger.seq,
            "rollback_ledger_seq": rollback_ledger.seq if rollback_ledger else None,
            "evicted_by_module": final_receipt.evicted_by_module,
            "state": final_receipt.state.to_dict(),
        }

    def publish_update(
        self,
        expected_version: int,
        policy: Mapping[str, Any] | None = None,
        layers: Sequence[Mapping[str, Any]] | None = None,
        operator: str = "dispatch_admin",
        reason: str = "publish_update",
        strict_overlap: bool = True,
    ) -> dict[str, Any]:
        """Publish new policy/layers via registry and record audit receipt."""
        receipt = self.registry.publish(
            expected_version=expected_version,
            policy=policy,
            layers=layers,
            operator=operator,
            reason=reason,
            strict_overlap=strict_overlap,
        )
        ledger_rec = self.ledger.append_receipt(
            event_type="PUBLISH",
            config_hash=receipt.new_config_hash,
            payload={
                "version": receipt.state.version,
                "reason": reason,
                "evicted": receipt.evicted_by_module,
            },
            actor=operator,
        )
        return {
            "receipt": receipt.to_dict(),
            "ledger_seq": ledger_rec.seq,
        }

    def rollback_version(
        self,
        expected_version: int,
        target_version: int | None = None,
        operator: str = "dispatch_admin",
        reason: str = "manual_rollback",
    ) -> dict[str, Any]:
        """Roll back active config under optimistic lock and record audit receipt."""
        receipt = self.registry.rollback(
            expected_version=expected_version,
            target_version=target_version,
            reason=reason,
            operator=operator,
        )
        ledger_rec = self.ledger.append_receipt(
            event_type="ROLLBACK",
            config_hash=receipt.new_config_hash,
            payload={
                "version": receipt.state.version,
                "target_version": target_version,
                "reason": reason,
                "evicted": receipt.evicted_by_module,
            },
            actor=operator,
        )
        return {
            "receipt": receipt.to_dict(),
            "ledger_seq": ledger_rec.seq,
        }

    def evaluate_uplift_and_probe(
        self,
        buckets: Mapping[str, Mapping[str, Any]],
        control_bucket: str = "control",
        oos_payload: Mapping[str, Any] | None = None,
        requests: Sequence[Mapping[str, Any]] | None = None,
        at_utc: str | None = None,
    ) -> dict[str, Any]:
        """Run commute uplift evaluation and optional offline probe suite."""
        uplift_report: UpliftEvaluationReport = self.uplift.evaluate_buckets(
            raw_buckets=buckets,
            control_bucket=control_bucket,
        )
        probe_report: ProbeSuiteReport | None = None
        if oos_payload is not None and requests is not None:
            state = self.registry.get_state()
            probe_report = self.probe.run_probe_suite(
                requests=requests,
                layers=state.layers,
                at_utc=at_utc or _utc_now_iso(),
                oos_payload=oos_payload,
                policy_dict=state.policy,
            )
        return {
            "uplift": uplift_report.to_dict(),
            "probe": probe_report.to_dict() if probe_report else None,
        }

    def get_ledger_chain(self, limit: int | None = None) -> dict[str, Any]:
        """Return ledger snapshot, verification verdict, and recent entries."""
        state = self.registry.get_state()
        snapshot = self.ledger.get_snapshot(config_hash=state.config_hash)
        entries = [rec.to_dict() for rec in self.ledger.list_entries(limit=limit)]
        return {
            "snapshot": snapshot.to_dict(),
            "entries": entries,
        }

    @staticmethod
    def _extract_density(raw_requests: Sequence[Mapping[str, Any]], dispatch_id: str) -> float | None:
        for req in raw_requests:
            if str(req.get("dispatch_id", "")).strip() == dispatch_id:
                val = req.get("stop_density_per_km")
                return float(val) if isinstance(val, (int, float)) else None
        return None
