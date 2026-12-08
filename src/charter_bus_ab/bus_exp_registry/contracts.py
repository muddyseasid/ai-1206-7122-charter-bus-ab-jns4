"""Contracts and optimistic locking exceptions for the charter bus experiment registry."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


DEFAULT_SLOT_KEY = "charter_bus_active"


class RegistryValidationError(ValueError):
    """Raised when experiment policy or layer configurations fail validation."""


class StaleVersionError(RuntimeError):
    """Raised when expected_version does not match the active version inside BEGIN IMMEDIATE."""

    def __init__(self, expected_version: int, actual_version: int) -> None:
        super().__init__(
            f"Stale expected_version={expected_version}; active_version={actual_version}"
        )
        self.expected_version = expected_version
        self.actual_version = actual_version


@dataclass(frozen=True)
class ExperimentStateSnapshot:
    """Active persisted experiment configuration, breaker phase, and config_hash."""

    version: int
    config_hash: str
    breaker_state: str
    policy: dict[str, Any]
    layers: list[dict[str, Any]]
    updated_utc: str
    updated_by: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize active state snapshot."""
        return asdict(self)


@dataclass(frozen=True)
class ExperimentRevision:
    """Immutable historical revision entry recorded in SQLite WAL."""

    version: int
    config_hash: str
    action: str
    breaker_state: str
    reason: str
    operator: str
    created_utc: str
    parent_version: int | None

    def to_dict(self) -> dict[str, Any]:
        """Serialize revision metadata."""
        return asdict(self)


@dataclass(frozen=True)
class InvalidationBroadcastReceipt:
    """Confirmation that downstream caches were invalidated after a config_hash update."""

    new_config_hash: str
    evicted_by_module: dict[str, int]
    state: ExperimentStateSnapshot

    def to_dict(self) -> dict[str, Any]:
        """Serialize mutation and invalidation broadcast receipt."""
        return {
            "new_config_hash": self.new_config_hash,
            "evicted_by_module": dict(self.evicted_by_module),
            "state": self.state.to_dict(),
        }
