"""Offline verification harness for batch invariance, Decimal logit oracle, OOD gate, and bucket safety."""

from __future__ import annotations

from decimal import Decimal, localcontext
from typing import Any, Mapping, Sequence

from charter_bus_ab.commute_ab_probe.contracts import ProbeCheckItem, ProbeSuiteReport
from charter_bus_ab.commute_uplift_eval.contracts import BucketStatus
from charter_bus_ab.commute_uplift_eval.service import CommuteUpliftEvalService
from charter_bus_ab.ontime_fault_breaker.service import (
    OntimeFaultBreakerService,
    shifted_logsumexp,
    shifted_softmax,
)
from charter_bus_ab.route_ortho_matrix.contracts import TOTAL_BASIS_POINTS
from charter_bus_ab.route_ortho_matrix.service import (
    RouteOrthoMatrixService,
    allocate_basis_points_largest_remainder,
)
from charter_bus_ab.shuttle_req_router.service import ShuttleReqRouterService


def decimal_logsumexp_oracle(logits: Sequence[float], temperature: float = 1.0) -> Decimal:
    """Compute reference LogSumExp(logits / T) using 60-digit Decimal arithmetic."""
    with localcontext() as ctx:
        ctx.prec = 60
        t = Decimal(str(temperature))
        scaled = [Decimal(str(x)) / t for x in logits]
        m = max(scaled)
        total = sum((v - m).exp() for v in scaled)
        return m + total.ln()


def decimal_softmax_oracle(logits: Sequence[float], temperature: float = 1.0) -> tuple[Decimal, ...]:
    """Compute reference Softmax probabilities using 60-digit Decimal arithmetic."""
    with localcontext() as ctx:
        ctx.prec = 60
        t = Decimal(str(temperature))
        scaled = [Decimal(str(x)) / t for x in logits]
        lse = decimal_logsumexp_oracle(logits, temperature=temperature)
        return tuple((v - lse).exp() for v in scaled)


class CommuteAbProbeService:
    """Runs offline sanity & invariant probes across router, matrix, breaker, and uplift modules."""

    def __init__(
        self,
        router: ShuttleReqRouterService | None = None,
        matrix: RouteOrthoMatrixService | None = None,
        breaker: OntimeFaultBreakerService | None = None,
        uplift: CommuteUpliftEvalService | None = None,
    ) -> None:
        self.router = router or ShuttleReqRouterService()
        self.matrix = matrix or RouteOrthoMatrixService()
        self.breaker = breaker or OntimeFaultBreakerService()
        self.uplift = uplift or CommuteUpliftEvalService()

    def verify_batch_invariance(
        self,
        requests: Sequence[Mapping[str, Any]],
        layers: Sequence[Mapping[str, Any]],
        at_utc: str,
    ) -> ProbeCheckItem:
        """Assert single-item routing and batch routing produce identical orthogonal assignments."""
        salts = {str(layer["layer_id"]): str(layer.get("salt", layer["layer_id"])) for layer in layers}
        batch_routed = self.router.route_batch(requests, salts)
        mismatches = 0
        for raw_req, batch_item in zip(requests, batch_routed):
            single_item = self.router.route_single(raw_req, salts)
            if single_item.layer_bps != batch_item.layer_bps or single_item.features != batch_item.features:
                mismatches += 1
            single_decisions = [
                {k: v for k, v in d.to_dict().items() if k != "cache_hit"}
                for d in self.matrix.assign_all_layers(
                    layers=layers,
                    layer_bps=single_item.layer_bps,
                    corridor_id=single_item.corridor_id,
                    at_utc=at_utc,
                )
            ]
            batch_decisions = [
                {k: v for k, v in d.to_dict().items() if k != "cache_hit"}
                for d in self.matrix.assign_all_layers(
                    layers=layers,
                    layer_bps=batch_item.layer_bps,
                    corridor_id=batch_item.corridor_id,
                    at_utc=at_utc,
                )
            ]
            if single_decisions != batch_decisions:
                mismatches += 1

        # Also verify order-independent arbitration on reversed layer experiment ordering.
        reversed_layers = []
        for layer in layers:
            copied = dict(layer)
            copied["experiments"] = list(reversed(layer.get("experiments", ())))
            reversed_layers.append(copied)
        if batch_routed:
            probe_item = batch_routed[0]
            fwd = [
                (d.experiment_id, d.variant_name)
                for d in self.matrix.assign_all_layers(layers, probe_item.layer_bps, probe_item.corridor_id, at_utc)
            ]
            rev = [
                (d.experiment_id, d.variant_name)
                for d in self.matrix.assign_all_layers(reversed_layers, probe_item.layer_bps, probe_item.corridor_id, at_utc)
            ]
            if fwd != rev:
                mismatches += 1

        return ProbeCheckItem(
            check_name="batch_and_permutation_invariance",
            passed=(mismatches == 0),
            detail=f"checked {len(requests)} requests across {len(layers)} layers; mismatches={mismatches}",
            metrics={"request_count": len(requests), "mismatches": mismatches},
        )

    def verify_bps_conservation(self, layers: Sequence[Mapping[str, Any]]) -> ProbeCheckItem:
        """Assert every experiment's variant slices sum strictly to 10000 basis points."""
        checked = 0
        violations = 0
        for layer in layers:
            for exp in layer.get("experiments", ()):
                variants = [(str(v["name"]), float(v["weight"])) for v in exp.get("variants", ())]
                slices = allocate_basis_points_largest_remainder(variants)
                checked += 1
                total = sum(s.bps_allocation for s in slices)
                if total != TOTAL_BASIS_POINTS:
                    violations += 1
        return ProbeCheckItem(
            check_name="bps_conservation_10000",
            passed=(checked > 0 and violations == 0),
            detail=f"verified {checked} experiments; violations={violations}",
            metrics={"experiments_checked": checked, "violations": violations},
        )

    def verify_ood_and_extreme_logits(
        self,
        ood_cases: Sequence[Mapping[str, Any]],
        extreme_cases: Sequence[Mapping[str, Any]],
        policy_dict: Mapping[str, Any] | None = None,
    ) -> ProbeCheckItem:
        """Verify Helmholtz OOD rejection accuracy and <1e-6 Softmax precision against Decimal oracle."""
        ood_mismatches = 0
        for case in ood_cases:
            raw_slot = str(case.get("departure_slot", "08:00"))
            hh, mm = (int(p) for p in raw_slot.split(":"))
            assessment = self.breaker.assess_ood_tidal_traffic(
                logits=case.get("risk_logits", ()),
                stop_density_per_km=float(case["stop_density_per_km"]) if "stop_density_per_km" in case else None,
                departure_minutes=hh * 60 + mm,
                policy_dict=policy_dict,
            )
            if assessment.rejected != bool(case.get("expected_ood_rejected", False)):
                ood_mismatches += 1

        max_abs_err = 0.0
        for item in extreme_cases:
            logits = [float(x) for x in item.get("logits", ())]
            if not logits:
                continue
            temp = float((policy_dict or {}).get("breaker", {}).get("temperature", 1.25))
            lse_float = shifted_logsumexp(logits, temperature=temp)
            lse_oracle = float(decimal_logsumexp_oracle(logits, temperature=temp))
            max_abs_err = max(max_abs_err, abs(lse_float - lse_oracle))
            probs_float = shifted_softmax(logits, temperature=temp)
            probs_oracle = [float(p) for p in decimal_softmax_oracle(logits, temperature=temp)]
            for pf, po in zip(probs_float, probs_oracle):
                max_abs_err = max(max_abs_err, abs(pf - po))

        passed = (ood_mismatches == 0) and (max_abs_err < 1e-6)
        return ProbeCheckItem(
            check_name="ood_and_decimal_logit_precision",
            passed=passed,
            detail=f"ood_mismatches={ood_mismatches}, max_decimal_abs_err={max_abs_err:.2e}",
            metrics={
                "ood_cases": len(ood_cases),
                "ood_mismatches": ood_mismatches,
                "max_decimal_abs_err": max_abs_err,
            },
        )

    def verify_empty_and_zero_delay_guardrails(
        self,
        bucket_cases: Mapping[str, Mapping[str, Mapping[str, Any]]],
    ) -> ProbeCheckItem:
        """Verify EMPTY_BUCKET isolation, ZERO_DELAY_BUCKET validity, and zero-baseline protection."""
        failures: list[str] = []

        empty_case = bucket_cases.get("empty_vs_control")
        if empty_case:
            rep = self.uplift.evaluate_buckets(empty_case, control_bucket="control")
            if "treatment" not in rep.skipped_empty_buckets:
                failures.append("empty treatment bucket not classified as skipped_empty_buckets")
            if rep.buckets["treatment"].status != BucketStatus.EMPTY_BUCKET:
                failures.append("empty treatment status != EMPTY_BUCKET")

        zero_delay_case = bucket_cases.get("zero_delay_vs_control")
        if zero_delay_case:
            rep = self.uplift.evaluate_buckets(zero_delay_case, control_bucket="control")
            if "treatment" not in rep.zero_delay_buckets:
                failures.append("zero-delay treatment not classified as ZERO_DELAY_BUCKET")
            if rep.buckets["treatment"].delay_rate != 0.0:
                failures.append("zero-delay treatment delay_rate != 0.0")

        zero_base_case = bucket_cases.get("zero_baseline_delay")
        if zero_base_case:
            rep = self.uplift.evaluate_buckets(zero_base_case, control_bucket="control")
            delay_cmp = [c for c in rep.comparisons if c.metric_name == "delay_rate"]
            if not delay_cmp or delay_cmp[0].relative_uplift is not None or delay_cmp[0].status != "UNDEFINED_RELATIVE_ZERO_BASELINE":
                failures.append("zero-baseline relative delay uplift was not guarded")

        return ProbeCheckItem(
            check_name="empty_and_zero_delay_guardrails",
            passed=(len(failures) == 0),
            detail="; ".join(failures) if failures else "all empty/zero-delay/zero-baseline guards verified",
            metrics={"cases_checked": len(bucket_cases), "failure_count": len(failures)},
        )

    def run_probe_suite(
        self,
        requests: Sequence[Mapping[str, Any]],
        layers: Sequence[Mapping[str, Any]],
        at_utc: str,
        oos_payload: Mapping[str, Any],
        policy_dict: Mapping[str, Any] | None = None,
    ) -> ProbeSuiteReport:
        """Execute all four offline probe suites and return structured summary."""
        checks = (
            self.verify_batch_invariance(requests=requests, layers=layers, at_utc=at_utc),
            self.verify_bps_conservation(layers=layers),
            self.verify_ood_and_extreme_logits(
                ood_cases=oos_payload.get("ood_tidal_cases", ()),
                extreme_cases=oos_payload.get("extreme_logit_cases", ()),
                policy_dict=policy_dict,
            ),
            self.verify_empty_and_zero_delay_guardrails(
                bucket_cases=oos_payload.get("bucket_edge_cases", {}),
            ),
        )
        passed_count = sum(1 for c in checks if c.passed)
        return ProbeSuiteReport(
            all_passed=(passed_count == len(checks)),
            total_checks=len(checks),
            passed_checks=passed_count,
            failed_checks=len(checks) - passed_count,
            checks=checks,
        )
