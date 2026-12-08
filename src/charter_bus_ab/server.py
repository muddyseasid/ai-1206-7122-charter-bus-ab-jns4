"""Standard-library ThreadingHTTPServer JSON API for charter_bus_ab."""

from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import sys
from typing import Any
from urllib.parse import parse_qs, urlparse

from charter_bus_ab.bus_coordinator import CharterBusCoordinator
from charter_bus_ab.bus_exp_registry.contracts import RegistryValidationError, StaleVersionError
from charter_bus_ab.commute_uplift_eval.contracts import UpliftEvalError
from charter_bus_ab.ontime_fault_breaker.contracts import BreakerConfigError
from charter_bus_ab.route_ortho_matrix.contracts import OrthoMatrixError
from charter_bus_ab.shuttle_req_router.contracts import RouteRequestValidationError
from charter_bus_ab.srm_delay_watchdog.contracts import WatchdogInputError


ROUTES_CATALOG: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Service liveness and active config_hash"},
    {"method": "GET", "path": "/routes", "summary": "List registered HTTP API endpoints"},
    {"method": "POST", "path": "/api/ab/assign", "summary": "Deterministic orthogonal shuttle assignment"},
    {"method": "POST", "path": "/api/ab/guardrail", "summary": "SRM chi-square and Welford delay guardrail"},
    {"method": "POST", "path": "/api/ab/trip", "summary": "Evaluate and trip fault breaker with optional rollback"},
    {"method": "GET", "path": "/api/exp/state", "summary": "Inspect active experiment version and cache telemetry"},
    {"method": "POST", "path": "/api/exp/publish", "summary": "Publish experiment update under optimistic lock"},
    {"method": "POST", "path": "/api/exp/rollback", "summary": "Roll back experiment version and invalidate caches"},
    {"method": "POST", "path": "/api/eval/uplift", "summary": "Compute seat occupancy and on-time uplift CIs"},
    {"method": "GET", "path": "/api/ledger/chain", "summary": "Inspect and verify SHA-256 hash-chained ledger"},
]


class _InvalidRequestError(ValueError):
    """Raised when HTTP request JSON body or required fields are malformed."""


def _require_int(payload: dict[str, Any], key: str) -> int:
    val = payload.get(key)
    if isinstance(val, bool) or not isinstance(val, int):
        raise _InvalidRequestError(f"Field {key!r} must be an integer")
    return val


def create_http_server(
    coordinator: CharterBusCoordinator,
    host: str = "0.0.0.0",
    port: int = 8000,
) -> ThreadingHTTPServer:
    """Create a configured ThreadingHTTPServer bound to the provided coordinator."""

    class CharterBusHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            raw = (json.dumps(body, ensure_ascii=False) + "\n").encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                raise _InvalidRequestError("Missing Content-Length header")
            try:
                content_len = int(raw_len)
            except ValueError as exc:
                raise _InvalidRequestError("Invalid Content-Length header") from exc
            if content_len <= 0 or content_len > 2 * 1024 * 1024:
                raise _InvalidRequestError("Request body size out of bounds")
            raw_bytes = self.rfile.read(content_len)
            try:
                parsed = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise _InvalidRequestError(f"Malformed JSON body: {exc}") from exc
            if not isinstance(parsed, dict):
                raise _InvalidRequestError("JSON body must be an object")
            return parsed

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            try:
                if path == "/healthz":
                    snap = coordinator.registry.get_state()
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "status": "ok",
                            "service": "charter_bus_ab",
                            "version": snap.version,
                            "config_hash": snap.config_hash,
                            "breaker_state": snap.breaker_state,
                        },
                    )
                elif path == "/routes":
                    self._send_json(HTTPStatus.OK, {"routes": ROUTES_CATALOG})
                elif path == "/api/exp/state":
                    self._send_json(HTTPStatus.OK, coordinator.get_state())
                elif path == "/api/ledger/chain":
                    limit_raw = qs.get("limit", [None])[0]
                    limit = None
                    if limit_raw is not None:
                        try:
                            limit = int(limit_raw)
                        except ValueError as exc:
                            raise _InvalidRequestError("limit query parameter must be integer") from exc
                        if limit <= 0:
                            raise _InvalidRequestError("limit query parameter must be positive")
                    self._send_json(HTTPStatus.OK, coordinator.get_ledger_chain(limit=limit))
                else:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"error": f"Route not found: {path}", "code": "NOT_FOUND"},
                    )
            except _InvalidRequestError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc), "code": "INVALID_REQUEST"})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc), "code": "INTERNAL_ERROR"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json_body()
                if path == "/api/ab/assign":
                    if "requests" in body:
                        reqs = body["requests"]
                        if not isinstance(reqs, list) or not reqs:
                            raise _InvalidRequestError("requests must be a non-empty list")
                    else:
                        reqs = [body]
                    res = coordinator.assign_requests(
                        raw_requests=reqs,
                        at_utc=body.get("at_utc"),
                        actor=str(body.get("actor", "http_api")),
                        strict_overlap=bool(body.get("strict_overlap", True)),
                    )
                    self._send_json(HTTPStatus.OK, res)
                elif path == "/api/ab/guardrail":
                    obs = body.get("observed_counts")
                    exp = body.get("expected_bps")
                    delays = body.get("delay_observations", [])
                    if not isinstance(obs, dict) or not isinstance(exp, dict):
                        raise _InvalidRequestError("observed_counts and expected_bps objects are required")
                    if not isinstance(delays, list):
                        raise _InvalidRequestError("delay_observations must be a list")
                    res = coordinator.evaluate_guardrail(
                        observed_counts=obs,
                        expected_bps=exp,
                        delay_observations=delays,
                        total_trips=_require_int(body, "total_trips"),
                        delayed_trips=_require_int(body, "delayed_trips"),
                        full_load_missed_trips=_require_int(body, "full_load_missed_trips"),
                        baseline_delay_mean=float(body.get("baseline_delay_mean", 0.0)),
                        risk_logits=body.get("risk_logits"),
                        alpha=body.get("alpha"),
                    )
                    self._send_json(HTTPStatus.OK, res)
                elif path == "/api/ab/trip":
                    res = coordinator.trip_and_maybe_rollback(
                        expected_version=_require_int(body, "expected_version"),
                        total_trips=_require_int(body, "total_trips"),
                        delayed_trips=_require_int(body, "delayed_trips"),
                        full_load_missed_trips=_require_int(body, "full_load_missed_trips"),
                        risk_logits=body.get("risk_logits"),
                        auto_rollback=bool(body.get("auto_rollback", True)),
                        operator=str(body.get("operator", "http_api")),
                        reason=str(body.get("reason", "morning_peak_delay_fault")),
                    )
                    self._send_json(HTTPStatus.OK, res)
                elif path == "/api/exp/publish":
                    res = coordinator.publish_update(
                        expected_version=_require_int(body, "expected_version"),
                        policy=body.get("policy"),
                        layers=body.get("layers"),
                        operator=str(body.get("operator", "http_api")),
                        reason=str(body.get("reason", "publish_via_api")),
                        strict_overlap=bool(body.get("strict_overlap", True)),
                    )
                    self._send_json(HTTPStatus.OK, res)
                elif path == "/api/exp/rollback":
                    target_ver = body.get("target_version")
                    if target_ver is not None and (isinstance(target_ver, bool) or not isinstance(target_ver, int)):
                        raise _InvalidRequestError("target_version must be an integer when provided")
                    res = coordinator.rollback_version(
                        expected_version=_require_int(body, "expected_version"),
                        target_version=target_ver,
                        operator=str(body.get("operator", "http_api")),
                        reason=str(body.get("reason", "rollback_via_api")),
                    )
                    self._send_json(HTTPStatus.OK, res)
                elif path == "/api/eval/uplift":
                    buckets = body.get("buckets")
                    if not isinstance(buckets, dict) or not buckets:
                        raise _InvalidRequestError("buckets must be a non-empty object")
                    res = coordinator.evaluate_uplift_and_probe(
                        buckets=buckets,
                        control_bucket=str(body.get("control_bucket", "control")),
                        oos_payload=body.get("oos_payload"),
                        requests=body.get("requests"),
                        at_utc=body.get("at_utc"),
                    )
                    self._send_json(HTTPStatus.OK, res)
                else:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"error": f"Route not found: {path}", "code": "NOT_FOUND"},
                    )
            except StaleVersionError as exc:
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {
                        "error": str(exc),
                        "code": "STALE_VERSION",
                        "expected_version": exc.expected_version,
                        "actual_version": exc.actual_version,
                    },
                )
            except (
                _InvalidRequestError,
                RouteRequestValidationError,
                OrthoMatrixError,
                WatchdogInputError,
                BreakerConfigError,
                UpliftEvalError,
                RegistryValidationError,
                ValueError,
                TypeError,
            ) as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": str(exc), "code": "INVALID_REQUEST"},
                )
            except Exception as exc:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"error": str(exc), "code": "INTERNAL_ERROR"},
                )

    return ThreadingHTTPServer((host, port), CharterBusHandler)


def main(argv: list[str] | None = None) -> int:
    """Start the ThreadingHTTPServer for charter_bus_ab."""
    parser = argparse.ArgumentParser(description="charter_bus_ab HTTP JSON server")
    parser.add_argument("--host", default=os.environ.get("CHARTER_BUS_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("CHARTER_BUS_PORT", "8000")))
    parser.add_argument("--db", default=os.environ.get("CHARTER_BUS_DB_PATH", "/tmp/charter_bus_ab.sqlite"))
    parser.add_argument("--policy", default=os.environ.get("CHARTER_BUS_POLICY_PATH", "configs/charter_ab_policy.json"))
    parser.add_argument("--seed", default=os.environ.get("CHARTER_BUS_SEED_PATH", "configs/shuttle_layer_seed.json"))
    args = parser.parse_args(argv)

    coord = CharterBusCoordinator(db_path=args.db, policy_path=args.policy, seed_path=args.seed)
    server = create_http_server(coord, host=args.host, port=args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
