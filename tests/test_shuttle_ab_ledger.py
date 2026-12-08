"""Unit tests for shuttle_ab_ledger module."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from charter_bus_ab.bus_wal_db import BusWalDatabase
from charter_bus_ab.shuttle_ab_ledger.contracts import GENESIS_HASH, LedgerIntegrityError
from charter_bus_ab.shuttle_ab_ledger.service import ShuttleAbLedgerService


class TestShuttleAbLedger(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = BusWalDatabase(Path(self._tmp.name) / "ledger.sqlite")
        self.ledger = ShuttleAbLedgerService(self.db, initial_config_hash="cfg_h1")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_append_receipts_builds_valid_sha256_hash_chain(self) -> None:
        r1 = self.ledger.append_receipt("ASSIGN", "cfg_h1", {"dispatch_id": "DSP-1"}, actor="router")
        r2 = self.ledger.append_receipt("GUARDRAIL", "cfg_h1", {"srm": "ok"}, actor="watchdog")
        r3 = self.ledger.append_receipt("TRIP", "cfg_h2", {"delay_rate": 0.19}, actor="breaker")

        self.assertEqual(r1.seq, 1)
        self.assertEqual(r1.prev_hash, GENESIS_HASH)
        self.assertEqual(r2.prev_hash, r1.entry_hash)
        self.assertEqual(r3.prev_hash, r2.entry_hash)

        report = self.ledger.verify_chain()
        self.assertTrue(report.valid)
        self.assertEqual(report.total_entries, 3)
        self.assertEqual(report.head_hash, r3.entry_hash)

    def test_tampering_payload_detected_by_verify_chain(self) -> None:
        self.ledger.append_receipt("ASSIGN", "cfg_h1", {"variant": "control"}, actor="router")
        self.ledger.append_receipt("ASSIGN", "cfg_h1", {"variant": "treat"}, actor="router")

        with self.db.begin_immediate() as conn:
            conn.execute(
                "UPDATE ab_ledger_entries SET payload_json = ? WHERE seq = 1",
                ('{"variant":"tampered"}',),
            )

        report = self.ledger.verify_chain()
        self.assertFalse(report.valid)
        self.assertEqual(report.broken_seq, 1)
        self.assertEqual(report.failure_reason, "payload_digest_mismatch")

    def test_sequence_gap_detected_by_verify_chain(self) -> None:
        self.ledger.append_receipt("ASSIGN", "cfg_h1", {"id": 1})
        self.ledger.append_receipt("ASSIGN", "cfg_h1", {"id": 2})
        with self.db.begin_immediate() as conn:
            conn.execute("DELETE FROM ab_ledger_entries WHERE seq = 1")
        report = self.ledger.verify_chain()
        self.assertFalse(report.valid)
        self.assertEqual(report.broken_seq, 2)
        self.assertIn("sequence_gap", report.failure_reason or "")

    def test_snapshot_cache_binds_to_config_hash_and_invalidates(self) -> None:
        self.ledger.append_receipt("ASSIGN", "cfg_h1", {"id": 1})
        s1 = self.ledger.get_snapshot(config_hash="cfg_h1")
        s2 = self.ledger.get_snapshot(config_hash="cfg_h1")
        self.assertFalse(s1.cache_hit)
        self.assertTrue(s2.cache_hit)
        evicted = self.ledger.invalidate_cache("cfg_h2")
        self.assertEqual(evicted, 1)
        s3 = self.ledger.get_snapshot(config_hash="cfg_h2")
        self.assertFalse(s3.cache_hit)

    def test_atomic_json_export_writes_clean_document_and_leaves_no_tmp(self) -> None:
        self.ledger.append_receipt("PUBLISH", "cfg_h1", {"version": 1})
        export_path = Path(self._tmp.name) / "exports" / "ledger_export.json"
        written = self.ledger.export_json_atomic(export_path, config_hash="cfg_h1")
        self.assertTrue(written.is_file())
        data = json.loads(written.read_text(encoding="utf-8"))
        self.assertTrue(data["snapshot"]["integrity"]["valid"])
        self.assertEqual(len(data["entries"]), 1)
        leftover_tmps = list(written.parent.glob("*.tmp"))
        self.assertEqual(leftover_tmps, [])

    def test_rejects_empty_event_type_and_supports_limit_query(self) -> None:
        with self.assertRaises(LedgerIntegrityError):
            self.ledger.append_receipt("  ", "cfg_h1", {})
        for idx in range(5):
            self.ledger.append_receipt("ASSIGN", "cfg_h1", {"idx": idx})
        recent = self.ledger.list_entries(limit=2)
        self.assertEqual([r.seq for r in recent], [4, 5])


if __name__ == "__main__":
    unittest.main()
