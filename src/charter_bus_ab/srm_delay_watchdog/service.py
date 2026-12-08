"""SRM chi-square test (pure stdlib incomplete gamma) and Welford single-pass online reduction."""

from __future__ import annotations

import math
from typing import Iterable, Mapping

from charter_bus_ab.srm_delay_watchdog.contracts import (
    GuardrailWatchdogReport,
    SrmChiSquareResult,
    WatchdogInputError,
    WelfordAccumulatorState,
    WelfordSummary,
)


_ZERO_VAR_EPS = 1e-12


def _gamma_series_lower(a: float, x: float) -> float:
    """Evaluate regularized lower incomplete gamma P(a, x) via power series for x < a + 1."""
    if x <= 0.0:
        return 0.0
    gln = math.lgamma(a)
    ap = a
    term = 1.0 / a
    total = term
    for _ in range(400):
        ap += 1.0
        term *= x / ap
        total += term
        if abs(term) <= abs(total) * 1e-14:
            break
    log_prefactor = -x + a * math.log(x) - gln
    return min(1.0, max(0.0, total * math.exp(log_prefactor)))


def _gamma_cf_upper(a: float, x: float) -> float:
    """Evaluate regularized upper incomplete gamma Q(a, x) via modified Lentz continued fraction."""
    gln = math.lgamma(a)
    tiny = 1e-300
    b = x + 1.0 - a
    c = 1.0 / tiny
    d = 1.0 / b if abs(b) > tiny else 1.0 / tiny
    h = d
    for i in range(1, 400):
        an = -float(i) * (float(i) - a)
        b += 2.0
        d = an * d + b
        if abs(d) < tiny:
            d = tiny
        c = b + an / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) <= 1e-14:
            break
    log_prefactor = -x + a * math.log(x) - gln
    return min(1.0, max(0.0, math.exp(log_prefactor) * h))


def regularized_upper_gamma(a: float, x: float) -> float:
    """Compute Q(a, x) = Gamma(a, x) / Gamma(a) accurately across all x >= 0."""
    if a <= 0.0 or not math.isfinite(a):
        raise WatchdogInputError(f"Gamma shape parameter a must be positive, got {a}")
    if x < 0.0 or not math.isfinite(x):
        raise WatchdogInputError(f"Gamma argument x must be non-negative finite, got {x}")
    if x == 0.0:
        return 1.0
    if x < a + 1.0:
        return max(0.0, 1.0 - _gamma_series_lower(a, x))
    return _gamma_cf_upper(a, x)


class WelfordOnlineTracker:
    """Numerically stable Welford single-pass variance accumulator resistant to large offsets."""

    def __init__(self, initial_state: WelfordAccumulatorState | None = None) -> None:
        self.state = initial_state or WelfordAccumulatorState()

    def update(self, value: float) -> None:
        """Ingest one finite scalar observation in O(1) time and O(1) memory."""
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise WatchdogInputError(f"Observation must be numeric, got {value!r}")
        x = float(value)
        if not math.isfinite(x):
            raise WatchdogInputError(f"Observation must be finite, got {value!r}")

        n = self.state.count + 1
        delta = x - self.state.mean
        new_mean = self.state.mean + delta / float(n)
        delta2 = x - new_mean
        # Clamp m2 at 0.0 to eliminate floating-point rounding drift below zero.
        new_m2 = max(0.0, self.state.m2 + delta * delta2)

        self.state.count = n
        self.state.mean = new_mean
        self.state.m2 = new_m2
        if self.state.min_value is None or x < self.state.min_value:
            self.state.min_value = x
        if self.state.max_value is None or x > self.state.max_value:
            self.state.max_value = x

    def update_many(self, values: Iterable[float]) -> None:
        """Ingest an iterable stream of observations."""
        for item in values:
            self.update(item)

    def merge(self, other: WelfordOnlineTracker) -> WelfordOnlineTracker:
        """Merge two Welford accumulators via Chan's parallel combination formula."""
        a, b = self.state, other.state
        if a.count == 0:
            return WelfordOnlineTracker(
                WelfordAccumulatorState(b.count, b.mean, b.m2, b.min_value, b.max_value)
            )
        if b.count == 0:
            return WelfordOnlineTracker(
                WelfordAccumulatorState(a.count, a.mean, a.m2, a.min_value, a.max_value)
            )
        total = a.count + b.count
        delta = b.mean - a.mean
        combined_mean = a.mean + delta * (float(b.count) / float(total))
        combined_m2 = max(
            0.0,
            a.m2 + b.m2 + (delta * delta) * (float(a.count) * float(b.count) / float(total)),
        )
        return WelfordOnlineTracker(
            WelfordAccumulatorState(
                count=total,
                mean=combined_mean,
                m2=combined_m2,
                min_value=min(a.min_value, b.min_value) if a.min_value is not None and b.min_value is not None else None,
                max_value=max(a.max_value, b.max_value) if a.max_value is not None and b.max_value is not None else None,
            )
        )

    def summarize(self) -> WelfordSummary:
        """Produce variance, standard deviation, and zero-variance diagnostic status."""
        n = self.state.count
        if n == 0:
            return WelfordSummary(
                count=0,
                mean=0.0,
                sample_variance=0.0,
                population_variance=0.0,
                sample_std=0.0,
                min_value=None,
                max_value=None,
                variance_status="EMPTY_STREAM",
            )
        if n == 1:
            return WelfordSummary(
                count=1,
                mean=self.state.mean,
                sample_variance=0.0,
                population_variance=0.0,
                sample_std=0.0,
                min_value=self.state.min_value,
                max_value=self.state.max_value,
                variance_status="INSUFFICIENT_SAMPLES",
            )
        sample_var = max(0.0, self.state.m2 / float(n - 1))
        pop_var = max(0.0, self.state.m2 / float(n))
        sample_std = math.sqrt(sample_var)
        status = "ZERO_VARIANCE" if sample_var <= _ZERO_VAR_EPS else "NOMINAL"
        return WelfordSummary(
            count=n,
            mean=self.state.mean,
            sample_variance=sample_var,
            population_variance=pop_var,
            sample_std=sample_std,
            min_value=self.state.min_value,
            max_value=self.state.max_value,
            variance_status=status,
        )


class SrmDelayWatchdogService:
    """Monitors assignment traffic split fidelity (SRM) and delay variance stability."""

    def __init__(self, default_alpha: float = 0.001) -> None:
        if not (0.0 < default_alpha < 1.0):
            raise WatchdogInputError(f"alpha must lie in (0, 1), got {default_alpha}")
        self.default_alpha = default_alpha

    def evaluate_srm(
        self,
        observed_counts: Mapping[str, int],
        expected_bps: Mapping[str, int | float],
        alpha: float | None = None,
    ) -> SrmChiSquareResult:
        """Run Pearson's chi-square SRM test against expected basis-point weights."""
        eff_alpha = self.default_alpha if alpha is None else float(alpha)
        if not (0.0 < eff_alpha < 1.0):
            raise WatchdogInputError(f"alpha must lie in (0, 1), got {eff_alpha}")
        if not expected_bps or len(expected_bps) < 2:
            raise WatchdogInputError("SRM chi-square test requires at least two variants")

        cleaned_weights: dict[str, float] = {}
        for k, v in expected_bps.items():
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)) or float(v) <= 0.0:
                raise WatchdogInputError(f"Expected weight for {k!r} must be positive finite")
            cleaned_weights[str(k)] = float(v)

        cleaned_obs: dict[str, int] = {}
        for k in cleaned_weights:
            obs_val = observed_counts.get(k, 0)
            if isinstance(obs_val, bool) or not isinstance(obs_val, int) or obs_val < 0:
                raise WatchdogInputError(f"Observed count for {k!r} must be a non-negative integer")
            cleaned_obs[k] = obs_val

        extra_keys = set(observed_counts.keys()) - set(cleaned_weights.keys())
        if extra_keys:
            raise WatchdogInputError(f"Unexpected observed variants missing from expected_bps: {sorted(extra_keys)}")

        total_obs = sum(cleaned_obs.values())
        df = len(cleaned_weights) - 1
        if total_obs == 0:
            return SrmChiSquareResult(
                total_observed=0,
                degrees_of_freedom=df,
                chi_square_stat=0.0,
                p_value=1.0,
                alpha=eff_alpha,
                srm_detected=False,
                status="EMPTY_OBSERVATIONS",
                expected_counts={k: 0.0 for k in cleaned_weights},
                observed_counts=cleaned_obs,
                max_rel_deviation=0.0,
            )

        weight_sum = sum(cleaned_weights.values())
        expected_counts: dict[str, float] = {}
        chi_sq = 0.0
        max_rel_dev = 0.0
        for variant, weight in cleaned_weights.items():
            exp_cnt = float(total_obs) * (weight / weight_sum)
            expected_counts[variant] = round(exp_cnt, 6)
            obs_cnt = float(cleaned_obs[variant])
            diff = obs_cnt - exp_cnt
            chi_sq += (diff * diff) / exp_cnt
            rel_dev = abs(diff) / exp_cnt
            if rel_dev > max_rel_dev:
                max_rel_dev = rel_dev

        p_value = regularized_upper_gamma(float(df) / 2.0, chi_sq / 2.0)
        srm_detected = p_value < eff_alpha
        status = "SRM_ALERT" if srm_detected else "SRM_OK"
        return SrmChiSquareResult(
            total_observed=total_obs,
            degrees_of_freedom=df,
            chi_square_stat=round(chi_sq, 8),
            p_value=p_value,
            alpha=eff_alpha,
            srm_detected=srm_detected,
            status=status,
            expected_counts=expected_counts,
            observed_counts=cleaned_obs,
            max_rel_deviation=round(max_rel_dev, 8),
        )

    def summarize_delay_stream(self, delay_observations: Iterable[float]) -> WelfordSummary:
        """Compute Welford single-pass mean and variance over morning-peak delay stream."""
        tracker = WelfordOnlineTracker()
        tracker.update_many(delay_observations)
        return tracker.summarize()

    def compute_z_score_safe(
        self,
        summary: WelfordSummary,
        baseline_mean: float,
    ) -> tuple[float, str]:
        """Compute standard-error z-score while preventing zero-variance division errors."""
        if not math.isfinite(float(baseline_mean)):
            raise WatchdogInputError("baseline_mean must be finite")
        if summary.count < 2:
            return 0.0, "INSUFFICIENT_SAMPLES"
        if summary.sample_std <= _ZERO_VAR_EPS or summary.variance_status == "ZERO_VARIANCE":
            return 0.0, "ZERO_VARIANCE_SAFE_SKIP"
        std_err = summary.sample_std / math.sqrt(float(summary.count))
        if std_err <= _ZERO_VAR_EPS:
            return 0.0, "ZERO_VARIANCE_SAFE_SKIP"
        z_val = (summary.mean - float(baseline_mean)) / std_err
        return round(z_val, 8), "NOMINAL"

    def evaluate_guardrail(
        self,
        observed_counts: Mapping[str, int],
        expected_bps: Mapping[str, int | float],
        delay_observations: Iterable[float],
        baseline_delay_mean: float = 0.0,
        alpha: float | None = None,
    ) -> GuardrailWatchdogReport:
        """Run both SRM chi-square test and Welford delay variance watchdog."""
        srm_res = self.evaluate_srm(observed_counts, expected_bps, alpha=alpha)
        summary = self.summarize_delay_stream(delay_observations)
        z_score, z_status = self.compute_z_score_safe(summary, baseline_delay_mean)
        healthy = (not srm_res.srm_detected) and srm_res.status != "EMPTY_OBSERVATIONS"
        return GuardrailWatchdogReport(
            srm=srm_res,
            delay_summary=summary,
            baseline_z_score=z_score,
            z_score_status=z_status,
            healthy=healthy,
        )
