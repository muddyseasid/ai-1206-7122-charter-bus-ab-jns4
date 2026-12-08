"""Wilson score CI, Newcombe difference CI, and empty/zero-delay safe uplift evaluation."""

from __future__ import annotations

import math
from typing import Any, Mapping

from charter_bus_ab.commute_uplift_eval.contracts import (
    BucketMetricObservation,
    BucketMetricSummary,
    BucketStatus,
    MetricComparisonResult,
    UpliftEvalError,
    UpliftEvaluationReport,
)


_DEFAULT_Z = 1.959963984540054


def wilson_score_interval(
    successes: int,
    trials: int,
    z: float = _DEFAULT_Z,
) -> tuple[float, float]:
    """Compute Wilson score confidence interval for a binomial proportion in [0, 1]."""
    if trials <= 0:
        raise UpliftEvalError(f"trials must be positive for Wilson CI, got {trials}")
    if successes < 0 or successes > trials:
        raise UpliftEvalError(f"successes={successes} out of bounds [0, {trials}]")
    p = float(successes) / float(trials)
    n = float(trials)
    z2 = z * z
    denom = 1.0 + z2 / n
    center = (p + z2 / (2.0 * n)) / denom
    half_width = (z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * n)) / n)) / denom
    low = max(0.0, round(center - half_width, 8))
    high = min(1.0, round(center + half_width, 8))
    return low, high


def newcombe_difference_ci(
    succ_treat: int,
    n_treat: int,
    succ_ctrl: int,
    n_ctrl: int,
    z: float = _DEFAULT_Z,
) -> tuple[float, float]:
    """Compute Newcombe-Wilson hybrid confidence interval for difference p_treat - p_ctrl."""
    l_t, u_t = wilson_score_interval(succ_treat, n_treat, z=z)
    l_c, u_c = wilson_score_interval(succ_ctrl, n_ctrl, z=z)
    p_t = float(succ_treat) / float(n_treat)
    p_c = float(succ_ctrl) / float(n_ctrl)
    diff = p_t - p_c
    low = diff - math.sqrt((p_t - l_t) ** 2 + (u_c - p_c) ** 2)
    high = diff + math.sqrt((u_t - p_t) ** 2 + (p_c - l_c) ** 2)
    return max(-1.0, round(low, 8)), min(1.0, round(high, 8))


class CommuteUpliftEvalService:
    """Evaluates seat occupancy and on-time uplift while guarding empty and zero-delay buckets."""

    def __init__(self, confidence_z: float = _DEFAULT_Z) -> None:
        if confidence_z <= 0.0 or not math.isfinite(confidence_z):
            raise UpliftEvalError("confidence_z must be finite and positive")
        self.confidence_z = float(confidence_z)

    def parse_observation(self, bucket_name: str, raw: Mapping[str, Any]) -> BucketMetricObservation:
        """Validate and construct one bucket observation record."""
        name = str(bucket_name).strip()
        if not name:
            raise UpliftEvalError("bucket_name cannot be empty")
        if not isinstance(raw, Mapping):
            raise UpliftEvalError(f"Bucket {name!r} payload must be an object")

        total_trips = raw.get("total_trips", 0)
        ontime_trips = raw.get("ontime_trips", 0)
        occupied_seats = raw.get("occupied_seats", 0)
        total_seats = raw.get("total_seats", 0)

        for field_name, val in (
            ("total_trips", total_trips),
            ("ontime_trips", ontime_trips),
            ("occupied_seats", occupied_seats),
            ("total_seats", total_seats),
        ):
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise UpliftEvalError(f"{name}.{field_name} must be a non-negative integer")

        if ontime_trips > total_trips:
            raise UpliftEvalError(f"{name}.ontime_trips ({ontime_trips}) > total_trips ({total_trips})")
        if occupied_seats > total_seats:
            raise UpliftEvalError(f"{name}.occupied_seats ({occupied_seats}) > total_seats ({total_seats})")
        if total_trips > 0 and total_seats == 0:
            raise UpliftEvalError(f"{name}.total_seats must be > 0 when total_trips > 0")

        return BucketMetricObservation(
            bucket_name=name,
            total_trips=total_trips,
            ontime_trips=ontime_trips,
            occupied_seats=occupied_seats,
            total_seats=total_seats,
        )

    def summarize_bucket(self, obs: BucketMetricObservation) -> BucketMetricSummary:
        """Summarize a single bucket, isolating EMPTY_BUCKET from ZERO_DELAY_BUCKET."""
        if obs.total_trips == 0 or obs.total_seats == 0:
            return BucketMetricSummary(
                bucket_name=obs.bucket_name,
                status=BucketStatus.EMPTY_BUCKET,
                total_trips=0,
                ontime_trips=0,
                delayed_trips=0,
                occupied_seats=0,
                total_seats=0,
                ontime_rate=None,
                ontime_ci=None,
                delay_rate=None,
                delay_ci=None,
                seat_occupancy_rate=None,
                seat_occupancy_ci=None,
            )

        delayed_trips = obs.total_trips - obs.ontime_trips
        ontime_rate = round(float(obs.ontime_trips) / float(obs.total_trips), 8)
        delay_rate = round(float(delayed_trips) / float(obs.total_trips), 8)
        seat_rate = round(float(obs.occupied_seats) / float(obs.total_seats), 8)

        ontime_ci = wilson_score_interval(obs.ontime_trips, obs.total_trips, z=self.confidence_z)
        delay_ci = wilson_score_interval(delayed_trips, obs.total_trips, z=self.confidence_z)
        seat_ci = wilson_score_interval(obs.occupied_seats, obs.total_seats, z=self.confidence_z)

        status = (
            BucketStatus.ZERO_DELAY_BUCKET
            if delayed_trips == 0
            else BucketStatus.ACTIVE_NOMINAL
        )
        return BucketMetricSummary(
            bucket_name=obs.bucket_name,
            status=status,
            total_trips=obs.total_trips,
            ontime_trips=obs.ontime_trips,
            delayed_trips=delayed_trips,
            occupied_seats=obs.occupied_seats,
            total_seats=obs.total_seats,
            ontime_rate=ontime_rate,
            ontime_ci=ontime_ci,
            delay_rate=delay_rate,
            delay_ci=delay_ci,
            seat_occupancy_rate=seat_rate,
            seat_occupancy_ci=seat_ci,
        )

    def compare_proportion_metric(
        self,
        metric_name: str,
        treat_obs: BucketMetricObservation,
        treat_summary: BucketMetricSummary,
        ctrl_obs: BucketMetricObservation,
        ctrl_summary: BucketMetricSummary,
    ) -> MetricComparisonResult:
        """Compare one binomial metric between treatment and control buckets safely."""
        if treat_summary.status == BucketStatus.EMPTY_BUCKET or ctrl_summary.status == BucketStatus.EMPTY_BUCKET:
            return MetricComparisonResult(
                metric_name=metric_name,
                treatment_bucket=treat_summary.bucket_name,
                control_bucket=ctrl_summary.bucket_name,
                status="SKIPPED_EMPTY_BUCKET",
                control_rate=getattr(ctrl_summary, metric_name),
                treatment_rate=getattr(treat_summary, metric_name),
                absolute_diff=None,
                diff_ci=None,
                relative_uplift=None,
                statistically_significant=False,
            )

        if metric_name == "ontime_rate":
            s_t, n_t = treat_obs.ontime_trips, treat_obs.total_trips
            s_c, n_c = ctrl_obs.ontime_trips, ctrl_obs.total_trips
        elif metric_name == "delay_rate":
            s_t, n_t = treat_obs.total_trips - treat_obs.ontime_trips, treat_obs.total_trips
            s_c, n_c = ctrl_obs.total_trips - ctrl_obs.ontime_trips, ctrl_obs.total_trips
        elif metric_name == "seat_occupancy_rate":
            s_t, n_t = treat_obs.occupied_seats, treat_obs.total_seats
            s_c, n_c = ctrl_obs.occupied_seats, ctrl_obs.total_seats
        else:
            raise UpliftEvalError(f"Unsupported metric_name: {metric_name!r}")

        p_t = float(s_t) / float(n_t)
        p_c = float(s_c) / float(n_c)
        abs_diff = round(p_t - p_c, 8)
        diff_ci = newcombe_difference_ci(s_t, n_t, s_c, n_c, z=self.confidence_z)
        significant = (diff_ci[0] > 0.0) or (diff_ci[1] < 0.0)

        if p_c == 0.0:
            relative_uplift = None
            status = "UNDEFINED_RELATIVE_ZERO_BASELINE"
        else:
            relative_uplift = round((p_t - p_c) / p_c, 8)
            status = "VALID"

        return MetricComparisonResult(
            metric_name=metric_name,
            treatment_bucket=treat_summary.bucket_name,
            control_bucket=ctrl_summary.bucket_name,
            status=status,
            control_rate=round(p_c, 8),
            treatment_rate=round(p_t, 8),
            absolute_diff=abs_diff,
            diff_ci=diff_ci,
            relative_uplift=relative_uplift,
            statistically_significant=significant,
        )

    def evaluate_buckets(
        self,
        raw_buckets: Mapping[str, Mapping[str, Any]],
        control_bucket: str = "control",
    ) -> UpliftEvaluationReport:
        """Evaluate all experiment buckets against the control bucket safely."""
        if not isinstance(raw_buckets, Mapping) or not raw_buckets:
            raise UpliftEvalError("buckets mapping must not be empty")
        if control_bucket not in raw_buckets:
            raise UpliftEvalError(f"Missing control bucket {control_bucket!r}")

        parsed: dict[str, BucketMetricObservation] = {}
        summaries: dict[str, BucketMetricSummary] = {}
        for name in sorted(raw_buckets):
            obs = self.parse_observation(name, raw_buckets[name])
            parsed[name] = obs
            summaries[name] = self.summarize_bucket(obs)

        ctrl_obs = parsed[control_bucket]
        ctrl_summary = summaries[control_bucket]

        comparisons: list[MetricComparisonResult] = []
        for name in sorted(raw_buckets):
            if name == control_bucket:
                continue
            for metric_name in ("ontime_rate", "delay_rate", "seat_occupancy_rate"):
                comparisons.append(
                    self.compare_proportion_metric(
                        metric_name=metric_name,
                        treat_obs=parsed[name],
                        treat_summary=summaries[name],
                        ctrl_obs=ctrl_obs,
                        ctrl_summary=ctrl_summary,
                    )
                )

        skipped_empty = tuple(
            name for name, summary in summaries.items()
            if summary.status == BucketStatus.EMPTY_BUCKET
        )
        zero_delay = tuple(
            name for name, summary in summaries.items()
            if summary.status == BucketStatus.ZERO_DELAY_BUCKET
        )
        return UpliftEvaluationReport(
            control_bucket=control_bucket,
            buckets=summaries,
            comparisons=tuple(comparisons),
            skipped_empty_buckets=skipped_empty,
            zero_delay_buckets=zero_delay,
        )
