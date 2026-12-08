"""End-to-end integration tests for coordinator, CLI, and ThreadingHTTPServer API."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from charter_bus_ab.bus_coordinator import CharterBusCoordinator
from charter_bus_ab.cli import main as cli_main
from charter_bus_ab.server import create_http_server


class TestEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(__file__).resolve().parents[1]
        self.db_path = Path(self._tmp.name) / "e2e_bus.sqlite"
        self.policy_path = self.root / "configs" / "charter_ab_policy.json"
        self.seed_path = self.root / "configs" / "shuttle_layer_seed.json"
        self.coord = CharterBusCoordinator(
            db_path=self.db_path,
            policy_path=self.policy_path,
            seed_path=self.seed_path,
        )
        self.server = create_http_server(self.coord, host="127.0.0.1", port=0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self._tmp.cleanup()

    def _http(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        url = f"http://127.0.0.1:{self.port}{path}"
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_http_healthz_routes_and_state(self) -> None:
        st, health = self._http("GET", "/healthz")
        self.assertEqual(st, 200)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["version"], 1)

        st_r, routes = self._http("GET", "/routes")
        self.assertEqual(st_r, 200)
        paths = {r["path"] for r in routes["routes"]}
        self.assertIn("/api/ab/assign", paths)
        self.assertIn("/api/ab/trip", paths)

        st_s, state = self._http("GET", "/api/exp/state")
        self.assertEqual(st_s, 200)
        self.assertEqual(state["state"]["version"], 1)

    def test_http_assign_guardrail_and_ood_flow(self) -> None:
        req_doc = json.loads((self.root / "sample_data" / "shuttle_ab_requests.json").read_text(encoding="utf-8"))
        st, assign_out = self._http(
            "POST",
            "/api/ab/assign",
            {"requests": req_doc["requests"], "at_utc": req_doc["timestamp_utc"]},
        )
        self.assertEqual(st, 200)
        self.assertEqual(assign_out["count"], 4)
        self.assertEqual(assign_out["assignments"][0]["assignment_mode"], "ORTHOGONAL_ASSIGNED")

        # OOD tidal case should fall back safely instead of routing into experiment variants.
        oos_doc = json.loads((self.root / "sample_data" / "commute_oos_cases.json").read_text(encoding="utf-8"))
        st_ood, ood_out = self._http(
            "POST",
            "/api/ab/assign",
            {"requests": [oos_doc["ood_tidal_cases"][0]], "at_utc": req_doc["timestamp_utc"]},
        )
        self.assertEqual(st_ood, 200)
        self.assertEqual(ood_out["assignments"][0]["assignment_mode"], "OOD_SAFE_BASELINE")

        st_g, g_out = self._http(
            "POST",
            "/api/ab/guardrail",
            {
                "observed_counts": {"control": 500, "treat": 500},
                "expected_bps": {"control": 5000, "treat": 5000},
                "delay_observations": [0.04, 0.05, 0.03, 0.04],
                "total_trips": 100,
                "delayed_trips": 4,
                "full_load_missed_trips": 1,
            },
        )
        self.assertEqual(st_g, 200)
        self.assertTrue(g_out["watchdog"]["healthy"])

    def test_http_publish_trip_rollback_and_ledger_chain(self) -> None:
        state_v1 = self.coord.registry.get_state()
        st_pub, pub_out = self._http(
            "POST",
            "/api/exp/publish",
            {"expected_version": state_v1.version, "reason": "canary_publish"},
        )
        self.assertEqual(st_pub, 200)
        v2 = pub_out["receipt"]["state"]["version"]
        self.assertEqual(v2, 2)

        # Stale version returns HTTP 409 Conflict JSON.
        st_stale, stale_out = self._http(
            "POST",
            "/api/exp/publish",
            {"expected_version": 1, "reason": "stale"},
        )
        self.assertEqual(st_stale, 409)
        self.assertEqual(stale_out["code"], "STALE_VERSION")

        # Trip breaker and auto-rollback.
        st_trip, trip_out = self._http(
            "POST",
            "/api/ab/trip",
            {
                "expected_version": v2,
                "total_trips": 100,
                "delayed_trips": 22,
                "full_load_missed_trips": 14,
                "auto_rollback": True,
            },
        )
        self.assertEqual(st_trip, 200)
        self.assertTrue(trip_out["tripped"])
        self.assertTrue(trip_out["rolled_back"])

        # Manual rollback on current version also works.
        cur_ver = trip_out["state"]["version"]
        st_rb, rb_out = self._http(
            "POST",
            "/api/exp/rollback",
            {"expected_version": cur_ver, "target_version": 1, "reason": "verify_manual_rollback"},
        )
        self.assertEqual(st_rb, 200)
        self.assertEqual(rb_out["receipt"]["state"]["version"], cur_ver + 1)

        st_l, ledger_out = self._http("GET", "/api/ledger/chain")
        self.assertEqual(st_l, 200)
        self.assertTrue(ledger_out["snapshot"]["integrity"]["valid"])
        self.assertGreaterEqual(ledger_out["snapshot"]["total_entries"], 4)

    def test_http_uplift_and_bad_requests_return_400(self) -> None:
        dirty = json.loads((self.root / "sample_data" / "delay_guardrail_dirty.json").read_text(encoding="utf-8"))
        st_u, u_out = self._http("POST", "/api/eval/uplift", {"buckets": dirty["uplift_buckets"]})
        self.assertEqual(st_u, 200)
        self.assertEqual(u_out["uplift"]["skipped_empty_buckets"], ["treat_express_skip"])

        # Bad vehicle_seats triggers HTTP 400 JSON.
        st_bad, bad_out = self._http(
            "POST",
            "/api/ab/assign",
            {
                "dispatch_id": "DSP-BAD",
                "commuter_id": "EMP-1",
                "corridor_id": "north_park",
                "stop_density_per_km": 1.2,
                "tidal_direction": "inbound_morning",
                "vehicle_seats": 999,
                "metro_hub": "M13",
                "departure_slot": "08:00",
            },
        )
        self.assertEqual(st_bad, 400)
        self.assertEqual(bad_out["code"], "INVALID_REQUEST")

        # Malformed raw JSON returns HTTP 400 JSON.
        raw_req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/ab/assign",
            data=b"{not-valid-json",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(raw_req, timeout=5)
            self.fail("Expected HTTP 400 for malformed JSON")
        except urllib.error.HTTPError as err:
            self.assertEqual(err.code, 400)
            payload = json.loads(err.read().decode("utf-8"))
            self.assertEqual(payload["code"], "INVALID_REQUEST")

    def test_cli_demo_and_degraded_commands(self) -> None:
        export_target = Path(self._tmp.name) / "cli_demo_export.json"
        rc_demo = cli_main(
            [
                "--policy",
                str(self.policy_path),
                "--seed",
                str(self.seed_path),
                "demo",
                "--requests",
                str(self.root / "sample_data" / "shuttle_ab_requests.json"),
                "--oos",
                str(self.root / "sample_data" / "commute_oos_cases.json"),
                "--export-path",
                str(export_target),
            ]
        )
        self.assertEqual(rc_demo, 0)
        self.assertTrue(export_target.is_file())

        rc_deg = cli_main(
            [
                "--policy",
                str(self.policy_path),
                "--seed",
                str(self.seed_path),
                "degraded",
                "--dirty",
                str(self.root / "sample_data" / "delay_guardrail_dirty.json"),
                "--oos",
                str(self.root / "sample_data" / "commute_oos_cases.json"),
            ]
        )
        self.assertEqual(rc_deg, 0)

    def test_cli_assign_breaker_and_eval_subcommands(self) -> None:
        rc_assign = cli_main(
            [
                "--db",
                str(self.db_path),
                "--policy",
                str(self.policy_path),
                "--seed",
                str(self.seed_path),
                "assign",
                "--corridor-id",
                "north_park",
                "--vehicle-seats",
                "45",
            ]
        )
        self.assertEqual(rc_assign, 0)

        rc_brk = cli_main(
            [
                "--db",
                str(self.db_path),
                "--policy",
                str(self.policy_path),
                "--seed",
                str(self.seed_path),
                "breaker",
                "--total-trips",
                "80",
                "--delayed-trips",
                "3",
                "--missed-trips",
                "1",
            ]
        )
        self.assertEqual(rc_brk, 0)

        rc_eval = cli_main(
            [
                "--db",
                str(self.db_path),
                "--policy",
                str(self.policy_path),
                "--seed",
                str(self.seed_path),
                "eval",
                "--buckets-file",
                str(self.root / "sample_data" / "delay_guardrail_dirty.json"),
                "--requests",
                str(self.root / "sample_data" / "shuttle_ab_requests.json"),
                "--oos",
                str(self.root / "sample_data" / "commute_oos_cases.json"),
            ]
        )
        self.assertEqual(rc_eval, 0)


if __name__ == "__main__":
    unittest.main()
