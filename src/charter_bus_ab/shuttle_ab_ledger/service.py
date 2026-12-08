"""SHA-256 hash-chained receipt ledger service with config_hash cache and fsync+os.replace export."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Any, Mapping
import uuid

from charter_bus_ab.bus_wal_db import BusWalDatabase, canonical_json, canonical_sha256
from charter_bus_ab.shuttle_ab_ledger.contracts import (
    GENESIS_HASH,
    LedgerCacheStats,
    LedgerIntegrityError,
    LedgerIntegrityReport,
    LedgerRecord,
    LedgerSnapshot,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class ShuttleAbLedgerService:
    """Maintains tamper-evident SHA-256 hash-chained dispatch and fault-breaker receipts."""

    def __init__(self, db: BusWalDatabase, initial_config_hash: str = "seed-init") -> None:
        self.db = db
        self._config_hash = initial_config_hash
        self._snapshot_cache: dict[tuple[str, int, str], LedgerSnapshot] = {}
        self._hits = 0
        self._misses = 0
        self._invalidations = 0

    @property
    def config_hash(self) -> str:
        """Current config_hash bound to the ledger summary cache."""
        return self._config_hash

    def invalidate_cache(self, new_config_hash: str) -> int:
        """Clear cached verification snapshots when upstream registry updates config_hash."""
        evicted = len(self._snapshot_cache)
        self._snapshot_cache.clear()
        self._config_hash = new_config_hash
        self._invalidations += 1
        return evicted

    def cache_stats(self) -> LedgerCacheStats:
        """Return cache telemetry."""
        return LedgerCacheStats(
            config_hash=self._config_hash,
            cached_snapshots=len(self._snapshot_cache),
            hits=self._hits,
            misses=self._misses,
            invalidations=self._invalidations,
        )

    @staticmethod
    def compute_entry_hash(
        seq: int,
        timestamp_utc: str,
        event_type: str,
        config_hash: str,
        actor: str,
        payload_digest: str,
        prev_hash: str,
    ) -> str:
        """Compute deterministic SHA-256 link hash for one ledger entry."""
        return canonical_sha256(
            {
                "seq": seq,
                "timestamp_utc": timestamp_utc,
                "event_type": event_type,
                "config_hash": config_hash,
                "actor": actor,
                "payload_digest": payload_digest,
                "prev_hash": prev_hash,
            }
        )

    def append_receipt(
        self,
        event_type: str,
        config_hash: str,
        payload: Mapping[str, Any],
        actor: str = "system",
        timestamp_utc: str | None = None,
    ) -> LedgerRecord:
        """Append one SHA-256 hash-chained receipt inside a SQLite BEGIN IMMEDIATE transaction."""
        etype = str(event_type).strip().upper()
        if not etype:
            raise LedgerIntegrityError("event_type must not be empty")
        ts = timestamp_utc or _utc_now_iso()
        payload_dict = dict(payload)
        payload_text = canonical_json(payload_dict)
        payload_digest = canonical_sha256(payload_dict)

        with self.db.begin_immediate() as conn:
            row = conn.execute(
                "SELECT seq, entry_hash FROM ab_ledger_entries ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            if row is None:
                next_seq = 1
                prev_hash = GENESIS_HASH
            else:
                next_seq = int(row["seq"]) + 1
                prev_hash = str(row["entry_hash"])

            entry_hash = self.compute_entry_hash(
                seq=next_seq,
                timestamp_utc=ts,
                event_type=etype,
                config_hash=config_hash,
                actor=actor,
                payload_digest=payload_digest,
                prev_hash=prev_hash,
            )
            conn.execute(
                """
                INSERT INTO ab_ledger_entries (
                    seq, timestamp_utc, event_type, config_hash, actor,
                    payload_json, payload_digest, prev_hash, entry_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    next_seq,
                    ts,
                    etype,
                    config_hash,
                    actor,
                    payload_text,
                    payload_digest,
                    prev_hash,
                    entry_hash,
                ),
            )

        self._snapshot_cache.clear()
        return LedgerRecord(
            seq=next_seq,
            timestamp_utc=ts,
            event_type=etype,
            config_hash=config_hash,
            actor=actor,
            payload=payload_dict,
            payload_digest=payload_digest,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
        )

    def list_entries(self, limit: int | None = None) -> list[LedgerRecord]:
        """Fetch ledger entries ordered by ascending sequence number."""
        with self.db.read_only() as conn:
            if limit is not None and limit > 0:
                rows = conn.execute(
                    """
                    SELECT * FROM (
                        SELECT * FROM ab_ledger_entries ORDER BY seq DESC LIMIT ?
                    ) sub ORDER BY seq ASC
                    """,
                    (int(limit),),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM ab_ledger_entries ORDER BY seq ASC").fetchall()

        records: list[LedgerRecord] = []
        for row in rows:
            records.append(
                LedgerRecord(
                    seq=int(row["seq"]),
                    timestamp_utc=str(row["timestamp_utc"]),
                    event_type=str(row["event_type"]),
                    config_hash=str(row["config_hash"]),
                    actor=str(row["actor"]),
                    payload=json.loads(str(row["payload_json"])),
                    payload_digest=str(row["payload_digest"]),
                    prev_hash=str(row["prev_hash"]),
                    entry_hash=str(row["entry_hash"]),
                )
            )
        return records

    def verify_chain(self) -> LedgerIntegrityReport:
        """Verify sequential numbering, payload digests, and SHA-256 hash links across all rows."""
        with self.db.read_only() as conn:
            rows = conn.execute("SELECT * FROM ab_ledger_entries ORDER BY seq ASC").fetchall()

        if not rows:
            return LedgerIntegrityReport(
                valid=True,
                total_entries=0,
                head_seq=0,
                head_hash=GENESIS_HASH,
            )

        expected_prev = GENESIS_HASH
        expected_seq = 1
        head_hash = GENESIS_HASH
        for row in rows:
            seq = int(row["seq"])
            if seq != expected_seq:
                return LedgerIntegrityReport(
                    valid=False,
                    total_entries=len(rows),
                    head_seq=int(rows[-1]["seq"]),
                    head_hash=str(rows[-1]["entry_hash"]),
                    broken_seq=seq,
                    failure_reason=f"sequence_gap: expected {expected_seq}, got {seq}",
                )

            try:
                payload_obj = json.loads(str(row["payload_json"]))
            except json.JSONDecodeError:
                return LedgerIntegrityReport(
                    valid=False,
                    total_entries=len(rows),
                    head_seq=int(rows[-1]["seq"]),
                    head_hash=str(rows[-1]["entry_hash"]),
                    broken_seq=seq,
                    failure_reason="corrupt_payload_json",
                )

            actual_payload_digest = canonical_sha256(payload_obj)
            if actual_payload_digest != str(row["payload_digest"]):
                return LedgerIntegrityReport(
                    valid=False,
                    total_entries=len(rows),
                    head_seq=int(rows[-1]["seq"]),
                    head_hash=str(rows[-1]["entry_hash"]),
                    broken_seq=seq,
                    failure_reason="payload_digest_mismatch",
                )

            if str(row["prev_hash"]) != expected_prev:
                return LedgerIntegrityReport(
                    valid=False,
                    total_entries=len(rows),
                    head_seq=int(rows[-1]["seq"]),
                    head_hash=str(rows[-1]["entry_hash"]),
                    broken_seq=seq,
                    failure_reason="prev_hash_link_broken",
                )

            recomputed_entry_hash = self.compute_entry_hash(
                seq=seq,
                timestamp_utc=str(row["timestamp_utc"]),
                event_type=str(row["event_type"]),
                config_hash=str(row["config_hash"]),
                actor=str(row["actor"]),
                payload_digest=str(row["payload_digest"]),
                prev_hash=str(row["prev_hash"]),
            )
            if recomputed_entry_hash != str(row["entry_hash"]):
                return LedgerIntegrityReport(
                    valid=False,
                    total_entries=len(rows),
                    head_seq=int(rows[-1]["seq"]),
                    head_hash=str(rows[-1]["entry_hash"]),
                    broken_seq=seq,
                    failure_reason="entry_hash_mismatch",
                )

            expected_prev = str(row["entry_hash"])
            head_hash = expected_prev
            expected_seq += 1

        return LedgerIntegrityReport(
            valid=True,
            total_entries=len(rows),
            head_seq=expected_seq - 1,
            head_hash=head_hash,
        )

    def get_snapshot(self, config_hash: str | None = None) -> LedgerSnapshot:
        """Return cached or freshly computed ledger summary bound to config_hash."""
        effective_hash = config_hash or self._config_hash
        if effective_hash != self._config_hash:
            self.invalidate_cache(effective_hash)

        with self.db.read_only() as conn:
            head_row = conn.execute(
                "SELECT seq, entry_hash FROM ab_ledger_entries ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            head_seq = int(head_row["seq"]) if head_row else 0
            head_hash = str(head_row["entry_hash"]) if head_row else GENESIS_HASH

        cache_key = (effective_hash, head_seq, head_hash)
        if cache_key in self._snapshot_cache:
            self._hits += 1
            cached = self._snapshot_cache[cache_key]
            return LedgerSnapshot(
                config_hash=cached.config_hash,
                total_entries=cached.total_entries,
                head_seq=cached.head_seq,
                head_hash=cached.head_hash,
                event_counts=cached.event_counts,
                integrity=cached.integrity,
                cache_hit=True,
            )

        self._misses += 1
        entries = self.list_entries()
        integrity = self.verify_chain()
        counts: dict[str, int] = {}
        for rec in entries:
            counts[rec.event_type] = counts.get(rec.event_type, 0) + 1

        snapshot = LedgerSnapshot(
            config_hash=effective_hash,
            total_entries=len(entries),
            head_seq=head_seq,
            head_hash=head_hash,
            event_counts=counts,
            integrity=integrity,
            cache_hit=False,
        )
        self._snapshot_cache[cache_key] = snapshot
        return snapshot

    def export_json_atomic(self, dest_path: str | Path, config_hash: str | None = None) -> Path:
        """Atomically export the verified ledger snapshot and entries via fsync + os.replace."""
        target = Path(dest_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        snapshot = self.get_snapshot(config_hash=config_hash)
        entries = [rec.to_dict() for rec in self.list_entries()]
        document = {
            "exported_utc": _utc_now_iso(),
            "snapshot": snapshot.to_dict(),
            "entries": entries,
        }
        encoded = (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

        tmp_name = f".{target.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        tmp_path = target.parent / tmp_name
        try:
            fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
            try:
                view = memoryview(encoded)
                written = 0
                while written < len(encoded):
                    written += os.write(fd, view[written:])
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(str(tmp_path), str(target))
        except Exception:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            raise
        return target
