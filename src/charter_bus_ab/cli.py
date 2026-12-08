"""Structured CLI entrypoint for charter_bus_ab (demo, degraded, assign, breaker, eval)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any, Sequence

from charter_bus_ab.bus_coordinator import CharterBusCoordinator, load_json_file
from charter_bus_ab.route_ortho_matrix.contracts import WindowConflictError
from charter_bus_ab.srm_delay_watchdog.service import WelfordOnlineTracker


def _build_coordinator(args: argparse.Namespace) -> CharterBusCoordinator:
    db_path = getattr(args, "db", None) or os.environ.get("CHARTER_BUS_DB_PATH")
    if not db_path:
        tmp_dir = Path(tempfile.gettempdir())
        db_path = str(tmp_dir / "charter_bus_ab_cli.sqlite")
    policy_path = getattr(args, "policy", None) or os.environ.get(
        "CHARTER_BUS_POLICY_PATH", "configs/charter_ab_policy.json"
    )
    seed_path = getattr(args, "seed", None) or os.environ.get(
        "CHARTER_BUS_SEED_PATH", "configs/shuttle_layer_seed.json"
    )
    return CharterBusCoordinator(db_path=db_path, policy_path=policy_path, seed_path=seed_path)


def _cmd_demo(args: argparse.Namespace) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_file = Path(tmp_dir) / "demo_bus.sqlite"
        export_file = Path(args.export_path) if args.export_path else Path(tmp_dir) / "demo_ledger.json"
        coord = CharterBusCoordinator(
            db_path=db_file,
            policy_path=args.policy,
            seed_path=args.seed,
        )
        req_doc = load_json_file(args.requests)
        oos_doc = load_json_file(args.oos)
        assign_res = coord.assign_requests(
            raw_requests=req_doc["requests"],
            at_utc=req_doc.get("timestamp_utc"),
            actor="cli_demo",
        )
        guardrail_res = coord.evaluate_guardrail(
            observed_counts={
                "control_regular": 402,
                "treat_express_skip": 348,
                "treat_dynamic_metro": 250,
            },
            expected_bps={
                "control_regular": 4000,
                "treat_express_skip": 3500,
                "treat_dynamic_metro": 2500,
            },
            delay_observations=[0.03, 0.04, 0.035, 0.05, 0.045, 0.04, 0.038],
            total_trips=100,
            delayed_trips=4,
            full_load_missed_trips=2,
            baseline_delay_mean=0.04,
            risk_logits=[4.2, 1.0, -1.1, -2.5],
        )
        uplift_res = coord.evaluate_uplift_and_probe(
            buckets={
                "control": {"total_trips": 60, "ontime_trips": 54, "occupied_seats": 1920, "total_seats": 2700},
                "treat_express_skip": {"total_trips": 60, "ontime_trips": 58, "occupied_seats": 2160, "total_seats": 2700},
            },
            control_bucket="control",
            oos_payload=oos_doc,
            requests=req_doc["requests"],
            at_utc=req_doc.get("timestamp_utc"),
        )
        exported_path = coord.ledger.export_json_atomic(export_file, config_hash=coord.registry.get_state().config_hash)
        chain_res = coord.get_ledger_chain()
        return {
            "mode": "demo",
            "status": "ok",
            "state": coord.get_state(),
            "assignments": assign_res,
            "guardrail": guardrail_res,
            "uplift_and_probe": uplift_res,
            "ledger_chain": chain_res["snapshot"],
            "exported_ledger_bytes": exported_path.stat().st_size,
        }


def _cmd_degraded(args: argparse.Namespace) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_file = Path(tmp_dir) / "degraded_bus.sqlite"
        coord = CharterBusCoordinator(
            db_path=db_file,
            policy_path=args.policy,
            seed_path=args.seed,
        )
        dirty_doc = load_json_file(args.dirty)
        oos_doc = load_json_file(args.oos)
        at_utc = dirty_doc["at_utc"]

        overlap_rejected = False
        overlap_detail = ""
        try:
            coord.matrix.compile_layer(
                {
                    "layer_id": "probe_overlap_layer",
                    "salt": "overlap_test",
                    "experiments": dirty_doc["overlapping_window_probe"],
                },
                strict_overlap=True,
            )
        except WindowConflictError as exc:
            overlap_rejected = True
            overlap_detail = str(exc)

        welford_large = WelfordOnlineTracker()
        welford_large.update_many(dirty_doc["welford_delay_streams"]["large_offset_minutes"])
        large_summary = welford_large.summarize()

        welford_zero = WelfordOnlineTracker()
        welford_zero.update_many(dirty_doc["welford_delay_streams"]["zero_variance_constant"])
        zero_summary = welford_zero.summarize()
        zero_z, zero_z_status = coord.watchdog.compute_z_score_safe(zero_summary, baseline_mean=0.05)

        srm_alert = coord.watchdog.evaluate_srm(
            observed_counts=dirty_doc["srm_observation"]["observed_counts"],
            expected_bps=dirty_doc["srm_observation"]["expected_bps"],
        )

        ood_assign = coord.assign_requests(
            raw_requests=oos_doc["ood_tidal_cases"],
            at_utc=at_utc,
            actor="cli_degraded",
        )

        # Publish a temporary risky version v2, then let delay spike trip and auto-rollback to v1.
        v1 = coord.registry.get_state()
        v2_layers = list(v1.layers)
        pub_res = coord.publish_update(
            expected_version=v1.version,
            layers=v2_layers,
            operator="cli_degraded",
            reason="canary_rollout_before_morning_rush",
        )
        v2_version = pub_res["receipt"]["state"]["version"]
        bm = dirty_doc["breaker_metrics"]
        trip_res = coord.trip_and_maybe_rollback(
            expected_version=v2_version,
            total_trips=bm["total_trips"],
            delayed_trips=bm["delayed_trips"],
            full_load_missed_trips=bm["full_load_missed_trips"],
            risk_logits=bm["risk_logits"],
            auto_rollback=True,
            operator="cli_degraded",
            reason="morning_rush_delay_and_miss_spike",
        )

        uplift_dirty = coord.uplift.evaluate_buckets(
            raw_buckets=dirty_doc["uplift_buckets"],
            control_bucket="control",
        )

        return {
            "mode": "degraded",
            "status": "degraded_safeguards_verified",
            "overlap_conflict_check": {
                "rejected": overlap_rejected,
                "detail": overlap_detail,
            },
            "welford_large_offset": {
                "sample_variance": large_summary.sample_variance,
                "non_negative": large_summary.sample_variance >= 0.0,
                "status": large_summary.variance_status,
            },
            "welford_zero_variance": {
                "sample_variance": zero_summary.sample_variance,
                "z_score": zero_z,
                "z_status": zero_z_status,
            },
            "srm_alert": srm_alert.to_dict(),
            "ood_assignments": ood_assign,
            "breaker_trip_and_rollback": trip_res,
            "uplift_dirty_buckets": uplift_dirty.to_dict(),
            "ledger_integrity": coord.ledger.verify_chain().to_dict(),
        }


def _cmd_assign(args: argparse.Namespace) -> dict[str, Any]:
    coord = _build_coordinator(args)
    if args.input:
        payload = load_json_file(args.input)
        raw_reqs = payload["requests"] if "requests" in payload else [payload]
        at_utc = args.at_utc or payload.get("timestamp_utc")
    else:
        raw_reqs = [
            {
                "dispatch_id": args.dispatch_id,
                "commuter_id": args.commuter_id,
                "corridor_id": args.corridor_id,
                "stop_density_per_km": args.stop_density,
                "tidal_direction": args.tidal_direction,
                "vehicle_seats": args.vehicle_seats,
                "metro_hub": args.metro_hub,
                "departure_slot": args.departure_slot,
            }
        ]
        at_utc = args.at_utc
    return coord.assign_requests(raw_requests=raw_reqs, at_utc=at_utc, actor="cli_assign")


def _cmd_breaker(args: argparse.Namespace) -> dict[str, Any]:
    coord = _build_coordinator(args)
    state = coord.registry.get_state()
    if args.trip:
        exp_ver = args.expected_version if args.expected_version is not None else state.version
        return coord.trip_and_maybe_rollback(
            expected_version=exp_ver,
            total_trips=args.total_trips,
            delayed_trips=args.delayed_trips,
            full_load_missed_trips=args.missed_trips,
            auto_rollback=args.auto_rollback,
            operator="cli_breaker",
        )
    evaluation = coord.breaker.evaluate_breaker(
        total_trips=args.total_trips,
        delayed_trips=args.delayed_trips,
        full_load_missed_trips=args.missed_trips,
        current_phase=state.breaker_state,
        policy_dict=state.policy,
        config_hash=state.config_hash,
    )
    return {
        "version": state.version,
        "config_hash": state.config_hash,
        "evaluation": evaluation.to_dict(),
    }


def _cmd_eval(args: argparse.Namespace) -> dict[str, Any]:
    coord = _build_coordinator(args)
    dirty_doc = load_json_file(args.buckets_file)
    buckets = dirty_doc.get("uplift_buckets", dirty_doc)
    oos_doc = load_json_file(args.oos) if args.oos else None
    req_doc = load_json_file(args.requests) if args.requests else None
    return coord.evaluate_uplift_and_probe(
        buckets=buckets,
        control_bucket=args.control_bucket,
        oos_payload=oos_doc,
        requests=req_doc.get("requests") if req_doc else None,
        at_utc=req_doc.get("timestamp_utc") if req_doc else None,
    )


def build_parser() -> argparse.ArgumentParser:
    """Construct CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="charter_bus_ab.cli",
        description="Enterprise charter bus orthogonal A/B routing and delay fault-breaker CLI",
    )
    parser.add_argument("--db", default=None, help="SQLite WAL path")
    parser.add_argument("--policy", default="configs/charter_ab_policy.json", help="Policy JSON path")
    parser.add_argument("--seed", default="configs/shuttle_layer_seed.json", help="Seed layers JSON path")

    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run end-to-end healthy orthogonal routing and audit demo")
    p_demo.add_argument("--requests", default="sample_data/shuttle_ab_requests.json")
    p_demo.add_argument("--oos", default="sample_data/commute_oos_cases.json")
    p_demo.add_argument("--export-path", default=None)

    p_deg = sub.add_parser("degraded", help="Run dirty-data degraded safeguards and breaker rollback demo")
    p_deg.add_argument("--dirty", default="sample_data/delay_guardrail_dirty.json")
    p_deg.add_argument("--oos", default="sample_data/commute_oos_cases.json")

    p_assign = sub.add_parser("assign", help="Assign single or batch charter dispatch requests")
    p_assign.add_argument("--input", default=None, help="JSON file with single request or requests list")
    p_assign.add_argument("--dispatch-id", default="DSP-CLI-001")
    p_assign.add_argument("--commuter-id", default="EMP-10001")
    p_assign.add_argument("--corridor-id", default="north_park")
    p_assign.add_argument("--stop-density", type=float, default=1.5)
    p_assign.add_argument("--tidal-direction", default="inbound_morning")
    p_assign.add_argument("--vehicle-seats", type=int, default=45)
    p_assign.add_argument("--metro-hub", default="M13-XIERQI")
    p_assign.add_argument("--departure-slot", default="08:00")
    p_assign.add_argument("--at-utc", default=None)

    p_brk = sub.add_parser("breaker", help="Evaluate or trip morning-peak delay fault breaker")
    p_brk.add_argument("--total-trips", type=int, default=100)
    p_brk.add_argument("--delayed-trips", type=int, default=5)
    p_brk.add_argument("--missed-trips", type=int, default=2)
    p_brk.add_argument("--trip", action="store_true")
    p_brk.add_argument("--expected-version", type=int, default=None)
    p_brk.add_argument("--auto-rollback", action="store_true")

    p_eval = sub.add_parser("eval", help="Evaluate uplift buckets and offline diagnostic probes")
    p_eval.add_argument("--buckets-file", default="sample_data/delay_guardrail_dirty.json")
    p_eval.add_argument("--control-bucket", default="control")
    p_eval.add_argument("--requests", default="sample_data/shuttle_ab_requests.json")
    p_eval.add_argument("--oos", default="sample_data/commute_oos_cases.json")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning process exit code."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    handlers = {
        "demo": _cmd_demo,
        "degraded": _cmd_degraded,
        "assign": _cmd_assign,
        "breaker": _cmd_breaker,
        "eval": _cmd_eval,
    }
    try:
        output = handlers[args.command](args)
    except Exception as exc:
        print(json.dumps({"error": str(exc), "command": args.command}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
