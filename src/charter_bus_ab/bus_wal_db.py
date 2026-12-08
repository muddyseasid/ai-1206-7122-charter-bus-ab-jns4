"""SQLite WAL storage engine with BEGIN IMMEDIATE transaction support and canonical hashing."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Iterator


def canonical_json(payload: Any) -> str:
    """Serialize payload to deterministic sorted-key UTF-8 JSON."""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def canonical_sha256(payload: Any) -> str:
    """Compute SHA-256 hex digest over deterministic canonical JSON."""
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


class BusWalDatabase:
    """Thread-safe SQLite WAL database wrapper supporting BEGIN IMMEDIATE transactions."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def connect(self) -> sqlite3.Connection:
        """Open a SQLite connection configured with WAL mode and manual transactions."""
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @contextmanager
    def begin_immediate(self) -> Iterator[sqlite3.Connection]:
        """Acquire an immediate write lock inside an explicit SQLite transaction."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    @contextmanager
    def read_only(self) -> Iterator[sqlite3.Connection]:
        """Open a read connection and close cleanly on exit."""
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        """Create experiment registry and hash-chained ledger tables if absent."""
        ddl_statements = (
            """
            CREATE TABLE IF NOT EXISTS exp_active_state (
                slot_key TEXT PRIMARY KEY,
                active_version INTEGER NOT NULL,
                config_hash TEXT NOT NULL,
                breaker_state TEXT NOT NULL,
                policy_json TEXT NOT NULL,
                layers_json TEXT NOT NULL,
                updated_utc TEXT NOT NULL,
                updated_by TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS exp_revision_history (
                version INTEGER PRIMARY KEY,
                config_hash TEXT NOT NULL,
                action TEXT NOT NULL,
                breaker_state TEXT NOT NULL,
                reason TEXT NOT NULL,
                operator TEXT NOT NULL,
                policy_json TEXT NOT NULL,
                layers_json TEXT NOT NULL,
                created_utc TEXT NOT NULL,
                parent_version INTEGER
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ab_ledger_entries (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp_utc TEXT NOT NULL,
                event_type TEXT NOT NULL,
                config_hash TEXT NOT NULL,
                actor TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                payload_digest TEXT NOT NULL,
                prev_hash TEXT NOT NULL,
                entry_hash TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_ledger_event_type
            ON ab_ledger_entries (event_type)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_ledger_config_hash
            ON ab_ledger_entries (config_hash)
            """,
        )
        with self.begin_immediate() as conn:
            for stmt in ddl_statements:
                conn.execute(stmt)
