"""Contracts for the tamper-evident SHA-256 hash-chained dispatch and breaker ledger."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


GENESIS_HASH = "0" * 64


class LedgerIntegrityError(RuntimeError):
    """Raised when hash-chain verification or atomic export encounters invalid state."""


@dataclass(frozen=True)
class LedgerRecord:
    """Single immutable hash-chained event receipt persisted in SQLite WAL."""

    seq: int
    timestamp_utc: str
    event_type: str
    config_hash: str
    actor: str
    payload: dict[str, Any]
    payload_digest: str
    prev_hash: str
    entry_hash: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize ledger record."""
        return asdict(self)


@dataclass(frozen=True)
class LedgerIntegrityReport:
    """Full hash-chain verification verdict across all recorded ledger entries."""

    valid: bool
    total_entries: int
    head_seq: int
    head_hash: str
    broken_seq: int | None = None
    failure_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize chain verification report."""
        return asdict(self)


@dataclass(frozen=True)
class LedgerSnapshot:
    """Cached summary snapshot bound to a specific config_hash."""

    config_hash: str
    total_entries: int
    head_seq: int
    head_hash: str
    event_counts: dict[str, int]
    integrity: LedgerIntegrityReport
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize ledger snapshot."""
        return {
            "config_hash": self.config_hash,
            "total_entries": self.total_entries,
            "head_seq": self.head_seq,
            "head_hash": self.head_hash,
            "event_counts": dict(self.event_counts),
            "integrity": self.integrity.to_dict(),
            "cache_hit": self.cache_hit,
        }


@dataclass(frozen=True)
class LedgerCacheStats:
    """Cache telemetry for config_hash-bound ledger summaries."""

    config_hash: str
    cached_snapshots: int
    hits: int
    misses: int
    invalidations: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize cache telemetry."""
        return asdict(self)
