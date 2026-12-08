"""SQLite WAL experiment registry with BEGIN IMMEDIATE optimistic locking and cache broadcast."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any, Callable, Mapping, Sequence

from charter_bus_ab.bus_exp_registry.contracts import (
    DEFAULT_SLOT_KEY,
    ExperimentRevision,
    ExperimentStateSnapshot,
    InvalidationBroadcastReceipt,
    RegistryValidationError,
    StaleVersionError,
)
from charter_bus_ab.bus_wal_db import BusWalDatabase, canonical_json, canonical_sha256
from charter_bus_ab.ontime_fault_breaker.contracts import BreakerPhase
from charter_bus_ab.ontime_fault_breaker.service import OntimeFaultBreakerService
from charter_bus_ab.route_ortho_matrix.service import RouteOrthoMatrixService
from charter_bus_ab.shuttle_ab_ledger.service import ShuttleAbLedgerService


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class BusExpRegistryService:
    """Manages versioned experiment rollouts, fault trips, rollbacks, and cache invalidation."""

    def __init__(
        self,
        db: BusWalDatabase,
        ortho_matrix: RouteOrthoMatrixService | None = None,
        fault_breaker: OntimeFaultBreakerService | None = None,
        ab_ledger: ShuttleAbLedgerService | None = None,
    ) -> None:
        self.db = db
        self._ortho_matrix = ortho_matrix
        self._fault_breaker = fault_breaker
        self._ab_ledger = ab_ledger
        self._extra_listeners: dict[str, Callable[[str], int]] = {}

    def register_invalidation_listener(
        self,
        module_name: str,
        callback: Callable[[str], int],
    ) -> None:
        """Attach an additional downstream cache invalidation callback."""
        self._extra_listeners[str(module_name)] = callback

    @staticmethod
    def compute_config_hash(
        policy: Mapping[str, Any],
        layers: Sequence[Mapping[str, Any]],
        breaker_state: str,
    ) -> str:
        """Compute canonical SHA-256 config_hash over policy, layers, and breaker phase."""
        return canonical_sha256(
            {
                "policy": dict(policy),
                "layers": list(layers),
                "breaker_state": str(breaker_state),
            }
        )

    def ensure_seeded(
        self,
        default_policy: Mapping[str, Any],
        default_layers: Sequence[Mapping[str, Any]],
        operator: str = "system_bootstrap",
    ) -> ExperimentStateSnapshot:
        """Seed initial version 1 atomically if no active experiment state exists yet."""
        policy_dict = dict(default_policy)
        layers_list = [dict(layer) for layer in default_layers]
        self._validate_bundle(policy_dict, layers_list, strict_overlap=True)
        now_utc = _utc_now_iso()
        breaker_state = BreakerPhase.CLOSED.value
        config_hash = self.compute_config_hash(policy_dict, layers_list, breaker_state)
        policy_json = canonical_json(policy_dict)
        layers_json = canonical_json(layers_list)

        with self.db.begin_immediate() as conn:
            row = conn.execute(
                "SELECT * FROM exp_active_state WHERE slot_key = ?",
                (DEFAULT_SLOT_KEY,),
            ).fetchone()
            if row is not None:
                snap = self._row_to_snapshot(row)
                self._broadcast_invalidation(snap.config_hash)
                return snap

            conn.execute(
                """
                INSERT INTO exp_active_state (
                    slot_key, active_version, config_hash, breaker_state,
                    policy_json, layers_json, updated_utc, updated_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    DEFAULT_SLOT_KEY,
                    1,
                    config_hash,
                    breaker_state,
                    policy_json,
                    layers_json,
                    now_utc,
                    operator,
                ),
            )
            conn.execute(
                """
                INSERT INTO exp_revision_history (
                    version, config_hash, action, breaker_state, reason,
                    operator, policy_json, layers_json, created_utc, parent_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    1,
                    config_hash,
                    "SEED_INIT",
                    breaker_state,
                    "initial_seed_bootstrap",
                    operator,
                    policy_json,
                    layers_json,
                    now_utc,
                    None,
                ),
            )

        self._broadcast_invalidation(config_hash)
        return ExperimentStateSnapshot(
            version=1,
            config_hash=config_hash,
            breaker_state=breaker_state,
            policy=policy_dict,
            layers=layers_list,
            updated_utc=now_utc,
            updated_by=operator,
        )

    def get_state(self) -> ExperimentStateSnapshot:
        """Read the current active experiment snapshot."""
        with self.db.read_only() as conn:
            row = conn.execute(
                "SELECT * FROM exp_active_state WHERE slot_key = ?",
                (DEFAULT_SLOT_KEY,),
            ).fetchone()
        if row is None:
            raise RegistryValidationError("Experiment registry has not been seeded")
        return self._row_to_snapshot(row)

    def list_revisions(self) -> list[ExperimentRevision]:
        """List all persisted experiment configuration revisions in ascending version order."""
        with self.db.read_only() as conn:
            rows = conn.execute(
                "SELECT * FROM exp_revision_history ORDER BY version ASC"
            ).fetchall()
        return [
            ExperimentRevision(
                version=int(r["version"]),
                config_hash=str(r["config_hash"]),
                action=str(r["action"]),
                breaker_state=str(r["breaker_state"]),
                reason=str(r["reason"]),
                operator=str(r["operator"]),
                created_utc=str(r["created_utc"]),
                parent_version=int(r["parent_version"]) if r["parent_version"] is not None else None,
            )
            for r in rows
        ]

    def publish(
        self,
        expected_version: int,
        policy: Mapping[str, Any] | None = None,
        layers: Sequence[Mapping[str, Any]] | None = None,
        operator: str = "dispatch_admin",
        reason: str = "publish_experiment_update",
        breaker_state: str = BreakerPhase.CLOSED.value,
        strict_overlap: bool = True,
    ) -> InvalidationBroadcastReceipt:
        """Publish new policy/layers under BEGIN IMMEDIATE optimistic lock and broadcast invalidation."""
        if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 1:
            raise RegistryValidationError("expected_version must be a positive integer")
        valid_phase = BreakerPhase(str(breaker_state)).value
        now_utc = _utc_now_iso()

        with self.db.begin_immediate() as conn:
            row = conn.execute(
                "SELECT * FROM exp_active_state WHERE slot_key = ?",
                (DEFAULT_SLOT_KEY,),
            ).fetchone()
            if row is None:
                raise RegistryValidationError("Experiment registry has not been seeded")

            actual_version = int(row["active_version"])
            if actual_version != expected_version:
                raise StaleVersionError(expected_version=expected_version, actual_version=actual_version)

            next_policy = dict(policy) if policy is not None else json.loads(str(row["policy_json"]))
            next_layers = (
                [dict(item) for item in layers]
                if layers is not None
                else json.loads(str(row["layers_json"]))
            )
            self._validate_bundle(next_policy, next_layers, strict_overlap=strict_overlap)

            next_version = actual_version + 1
            new_hash = self.compute_config_hash(next_policy, next_layers, valid_phase)
            policy_json = canonical_json(next_policy)
            layers_json = canonical_json(next_layers)

            conn.execute(
                """
                UPDATE exp_active_state
                SET active_version = ?, config_hash = ?, breaker_state = ?,
                    policy_json = ?, layers_json = ?, updated_utc = ?, updated_by = ?
                WHERE slot_key = ?
                """,
                (
                    next_version,
                    new_hash,
                    valid_phase,
                    policy_json,
                    layers_json,
                    now_utc,
                    operator,
                    DEFAULT_SLOT_KEY,
                ),
            )
            conn.execute(
                """
                INSERT INTO exp_revision_history (
                    version, config_hash, action, breaker_state, reason,
                    operator, policy_json, layers_json, created_utc, parent_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    next_version,
                    new_hash,
                    "PUBLISH",
                    valid_phase,
                    reason,
                    operator,
                    policy_json,
                    layers_json,
                    now_utc,
                    actual_version,
                ),
            )

        evicted = self._broadcast_invalidation(new_hash)
        snap = ExperimentStateSnapshot(
            version=next_version,
            config_hash=new_hash,
            breaker_state=valid_phase,
            policy=next_policy,
            layers=next_layers,
            updated_utc=now_utc,
            updated_by=operator,
        )
        return InvalidationBroadcastReceipt(
            new_config_hash=new_hash,
            evicted_by_module=evicted,
            state=snap,
        )

    def trip_breaker(
        self,
        expected_version: int,
        reason: str,
        operator: str = "ontime_fault_breaker",
        target_phase: BreakerPhase | str = BreakerPhase.OPEN_TRIPPED,
    ) -> InvalidationBroadcastReceipt:
        """Transition active breaker state inside BEGIN IMMEDIATE and broadcast cache invalidation."""
        if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 1:
            raise RegistryValidationError("expected_version must be a positive integer")
        phase_val = target_phase.value if isinstance(target_phase, BreakerPhase) else BreakerPhase(str(target_phase)).value
        now_utc = _utc_now_iso()

        with self.db.begin_immediate() as conn:
            row = conn.execute(
                "SELECT * FROM exp_active_state WHERE slot_key = ?",
                (DEFAULT_SLOT_KEY,),
            ).fetchone()
            if row is None:
                raise RegistryValidationError("Experiment registry has not been seeded")
            actual_version = int(row["active_version"])
            if actual_version != expected_version:
                raise StaleVersionError(expected_version=expected_version, actual_version=actual_version)

            cur_policy = json.loads(str(row["policy_json"]))
            cur_layers = json.loads(str(row["layers_json"]))
            next_version = actual_version + 1
            new_hash = self.compute_config_hash(cur_policy, cur_layers, phase_val)

            conn.execute(
                """
                UPDATE exp_active_state
                SET active_version = ?, config_hash = ?, breaker_state = ?,
                    updated_utc = ?, updated_by = ?
                WHERE slot_key = ?
                """,
                (next_version, new_hash, phase_val, now_utc, operator, DEFAULT_SLOT_KEY),
            )
            conn.execute(
                """
                INSERT INTO exp_revision_history (
                    version, config_hash, action, breaker_state, reason,
                    operator, policy_json, layers_json, created_utc, parent_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    next_version,
                    new_hash,
                    "TRIP_BREAKER",
                    phase_val,
                    reason,
                    operator,
                    str(row["policy_json"]),
                    str(row["layers_json"]),
                    now_utc,
                    actual_version,
                ),
            )

        evicted = self._broadcast_invalidation(new_hash)
        snap = ExperimentStateSnapshot(
            version=next_version,
            config_hash=new_hash,
            breaker_state=phase_val,
            policy=cur_policy,
            layers=cur_layers,
            updated_utc=now_utc,
            updated_by=operator,
        )
        return InvalidationBroadcastReceipt(
            new_config_hash=new_hash,
            evicted_by_module=evicted,
            state=snap,
        )

    def rollback(
        self,
        expected_version: int,
        target_version: int | None = None,
        reason: str = "fault_breaker_rollback",
        operator: str = "dispatch_admin",
        breaker_state: BreakerPhase | str = BreakerPhase.ROLLED_BACK,
    ) -> InvalidationBroadcastReceipt:
        """Roll back to a prior revision under BEGIN IMMEDIATE lock and broadcast invalidation."""
        if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 1:
            raise RegistryValidationError("expected_version must be a positive integer")
        phase_val = breaker_state.value if isinstance(breaker_state, BreakerPhase) else BreakerPhase(str(breaker_state)).value
        now_utc = _utc_now_iso()

        with self.db.begin_immediate() as conn:
            row = conn.execute(
                "SELECT * FROM exp_active_state WHERE slot_key = ?",
                (DEFAULT_SLOT_KEY,),
            ).fetchone()
            if row is None:
                raise RegistryValidationError("Experiment registry has not been seeded")
            actual_version = int(row["active_version"])
            if actual_version != expected_version:
                raise StaleVersionError(expected_version=expected_version, actual_version=actual_version)

            resolved_target = target_version if target_version is not None else actual_version - 1
            if resolved_target < 1 or resolved_target >= actual_version:
                raise RegistryValidationError(
                    f"Invalid rollback target_version={resolved_target} from active_version={actual_version}"
                )
            rev_row = conn.execute(
                "SELECT * FROM exp_revision_history WHERE version = ?",
                (resolved_target,),
            ).fetchone()
            if rev_row is None:
                raise RegistryValidationError(f"Target revision version={resolved_target} not found")

            target_policy = json.loads(str(rev_row["policy_json"]))
            target_layers = json.loads(str(rev_row["layers_json"]))
            next_version = actual_version + 1
            new_hash = self.compute_config_hash(target_policy, target_layers, phase_val)

            conn.execute(
                """
                UPDATE exp_active_state
                SET active_version = ?, config_hash = ?, breaker_state = ?,
                    policy_json = ?, layers_json = ?, updated_utc = ?, updated_by = ?
                WHERE slot_key = ?
                """,
                (
                    next_version,
                    new_hash,
                    phase_val,
                    str(rev_row["policy_json"]),
                    str(rev_row["layers_json"]),
                    now_utc,
                    operator,
                    DEFAULT_SLOT_KEY,
                ),
            )
            conn.execute(
                """
                INSERT INTO exp_revision_history (
                    version, config_hash, action, breaker_state, reason,
                    operator, policy_json, layers_json, created_utc, parent_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    next_version,
                    new_hash,
                    "ROLLBACK",
                    phase_val,
                    f"{reason} (to v{resolved_target})",
                    operator,
                    str(rev_row["policy_json"]),
                    str(rev_row["layers_json"]),
                    now_utc,
                    resolved_target,
                ),
            )

        evicted = self._broadcast_invalidation(new_hash)
        snap = ExperimentStateSnapshot(
            version=next_version,
            config_hash=new_hash,
            breaker_state=phase_val,
            policy=target_policy,
            layers=target_layers,
            updated_utc=now_utc,
            updated_by=operator,
        )
        return InvalidationBroadcastReceipt(
            new_config_hash=new_hash,
            evicted_by_module=evicted,
            state=snap,
        )

    def _broadcast_invalidation(self, new_config_hash: str) -> dict[str, int]:
        evicted: dict[str, int] = {}
        if self._ortho_matrix is not None:
            evicted["route_ortho_matrix"] = self._ortho_matrix.invalidate_cache(new_config_hash)
        if self._fault_breaker is not None:
            evicted["ontime_fault_breaker"] = self._fault_breaker.invalidate_cache(new_config_hash)
        if self._ab_ledger is not None:
            evicted["shuttle_ab_ledger"] = self._ab_ledger.invalidate_cache(new_config_hash)
        for mod_name, callback in sorted(self._extra_listeners.items()):
            evicted[mod_name] = int(callback(new_config_hash))
        return evicted

    def _validate_bundle(
        self,
        policy: Mapping[str, Any],
        layers: Sequence[Mapping[str, Any]],
        strict_overlap: bool,
    ) -> None:
        if not isinstance(layers, (list, tuple)) or not layers:
            raise RegistryValidationError("layers must be a non-empty list")
        validator = RouteOrthoMatrixService(initial_config_hash="validation")
        seen_layer_ids: set[str] = set()
        for layer_cfg in layers:
            lid = str(layer_cfg.get("layer_id", "")).strip()
            if not lid or lid in seen_layer_ids:
                raise RegistryValidationError(f"Duplicate or empty layer_id: {lid!r}")
            seen_layer_ids.add(lid)
            validator.compile_layer(layer_cfg, config_hash="validation", strict_overlap=strict_overlap)

        breaker_probe = OntimeFaultBreakerService(initial_config_hash="validation")
        breaker_probe.resolve_policy(policy_dict=policy, config_hash="validation")

    @staticmethod
    def _row_to_snapshot(row: Any) -> ExperimentStateSnapshot:
        return ExperimentStateSnapshot(
            version=int(row["active_version"]),
            config_hash=str(row["config_hash"]),
            breaker_state=str(row["breaker_state"]),
            policy=json.loads(str(row["policy_json"])),
            layers=json.loads(str(row["layers_json"])),
            updated_utc=str(row["updated_utc"]),
            updated_by=str(row["updated_by"]),
        )
