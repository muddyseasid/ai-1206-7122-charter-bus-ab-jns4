"""Seat occupancy and on-time uplift evaluator with empty-bucket and zero-delay guards."""

from charter_bus_ab.commute_uplift_eval.contracts import (
    BucketMetricObservation,
    BucketMetricSummary,
    BucketStatus,
    MetricComparisonResult,
    UpliftEvalError,
    UpliftEvaluationReport,
)
from charter_bus_ab.commute_uplift_eval.service import (
    CommuteUpliftEvalService,
    newcombe_difference_ci,
    wilson_score_interval,
)

__all__ = [
    "BucketMetricObservation",
    "BucketMetricSummary",
    "BucketStatus",
    "CommuteUpliftEvalService",
    "MetricComparisonResult",
    "UpliftEvalError",
    "UpliftEvaluationReport",
    "newcombe_difference_ci",
    "wilson_score_interval",
]
