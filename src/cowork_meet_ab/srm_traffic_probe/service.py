from __future__ import annotations

import math
from typing import Iterable

from .contracts import (
    ArmTrafficSample,
    SrmCheckResult,
    WelfordComparisonResult,
    WelfordStreamStats,
)


def _gamma_inc_series(a: float, x: float) -> float:
    """Lower regularized incomplete gamma P(a, x) via series expansion."""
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
    return total * math.exp(-x + a * math.log(x) - gln)


def _gamma_inc_cf(a: float, x: float) -> float:
    """Upper regularized incomplete gamma Q(a, x) via modified Lentz continued fraction."""
    gln = math.lgamma(a)
    tiny = 1e-300
    b = x + 1.0 - a
    c = 1.0 / tiny
    d = 1.0 / b if abs(b) > tiny else 1.0 / tiny
    h = d
    for i in range(1, 400):
        an = -i * (i - a)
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
    return math.exp(-x + a * math.log(x) - gln) * h


def chi_square_p_value(chi2_stat: float, df: int) -> float:
    """Computes upper-tail p-value P(Chi2(df) >= chi2_stat) using Python math only."""
    if df <= 0:
        raise ValueError("degrees of freedom must be positive")
    if chi2_stat <= 0.0:
        return 1.0
    if df == 1:
        return min(1.0, max(0.0, math.erfc(math.sqrt(chi2_stat / 2.0))))
    a = 0.5 * df
    x = 0.5 * chi2_stat
    if x < a + 1.0:
        p = 1.0 - _gamma_inc_series(a, x)
    else:
        p = _gamma_inc_cf(a, x)
    return min(1.0, max(0.0, p))


def welford_online_stats(
    values: Iterable[float],
    metric_name: str = "noshow_rate",
    eps: float = 1e-12,
) -> WelfordStreamStats:
    """Single-pass Welford variance & std calculation resilient to large constant offsets and zero variance."""
    count = 0
    mean = 0.0
    m2 = 0.0
    for raw_val in values:
        x = float(raw_val)
        if not math.isfinite(x):
            raise ValueError(f"non-finite value encountered in {metric_name}: {raw_val}")
        count += 1
        delta = x - mean
        mean += delta / count
        delta2 = x - mean
        m2 += delta * delta2

    if count == 0:
        return WelfordStreamStats(
            metric_name=metric_name,
            sample_count=0,
            mean=0.0,
            m2=0.0,
            sample_variance=0.0,
            population_variance=0.0,
            std_dev=0.0,
            zero_variance=True,
            status_code="EMPTY_STREAM",
        )
    if count == 1:
        return WelfordStreamStats(
            metric_name=metric_name,
            sample_count=1,
            mean=mean,
            m2=0.0,
            sample_variance=0.0,
            population_variance=0.0,
            std_dev=math.sqrt(eps),
            zero_variance=True,
            status_code="SINGLE_SAMPLE_ZERO_VARIANCE",
        )

    m2 = max(0.0, m2)
    sample_var = m2 / (count - 1)
    pop_var = m2 / count
    is_zero_var = sample_var <= 1e-15
    std_dev = math.sqrt(sample_var + eps)
    status = "ZERO_VARIANCE_METRIC" if is_zero_var else "OK"
    return WelfordStreamStats(
        metric_name=metric_name,
        sample_count=count,
        mean=mean,
        m2=m2,
        sample_variance=sample_var,
        population_variance=pop_var,
        std_dev=std_dev,
        zero_variance=is_zero_var,
        status_code=status,
    )


class SrmTrafficProbeService:
    """Monitors sample ratio mismatch (SRM) via Pearson chi-square and rate drift via Welford."""

    def __init__(self, default_alpha: float = 0.001, min_total_samples: int = 50, variance_eps: float = 1e-12) -> None:
        self.default_alpha = default_alpha
        self.min_total_samples = min_total_samples
        self.variance_eps = variance_eps

    def check_srm(
        self,
        experiment_id: str,
        arms: list[ArmTrafficSample],
        alpha: float | None = None,
    ) -> SrmCheckResult:
        eff_alpha = self.default_alpha if alpha is None else alpha
        if len(arms) < 2:
            total = sum(a.observed_count for a in arms)
            return SrmCheckResult(
                experiment_id=experiment_id,
                total_observed=total,
                degrees_of_freedom=0,
                chi_square_stat=0.0,
                p_value=1.0,
                alpha=eff_alpha,
                srm_detected=False,
                status_code="SINGLE_ARM_SKIPPED",
                arm_deviations={},
            )

        total_observed = sum(a.observed_count for a in arms)
        if total_observed <= 0:
            return SrmCheckResult(
                experiment_id=experiment_id,
                total_observed=0,
                degrees_of_freedom=len(arms) - 1,
                chi_square_stat=0.0,
                p_value=1.0,
                alpha=eff_alpha,
                srm_detected=False,
                status_code="EMPTY_TOTAL_TRAFFIC",
                arm_deviations={},
            )

        ratio_sum = sum(a.expected_ratio for a in arms)
        if ratio_sum <= 0.0 or any(a.expected_ratio <= 0.0 for a in arms):
            raise ValueError("all expected arm ratios must be strictly positive")

        chi2 = 0.0
        deviations: dict[str, dict[str, float]] = {}
        for arm in arms:
            norm_ratio = arm.expected_ratio / ratio_sum
            expected = total_observed * norm_ratio
            diff = arm.observed_count - expected
            chi2 += (diff * diff) / expected
            deviations[arm.arm_id] = {
                "observed": float(arm.observed_count),
                "expected": expected,
                "observed_share": arm.observed_count / total_observed,
                "expected_share": norm_ratio,
                "relative_skew": diff / expected,
            }

        df = len(arms) - 1
        p_val = chi_square_p_value(chi2, df)
        if total_observed < self.min_total_samples:
            return SrmCheckResult(
                experiment_id=experiment_id,
                total_observed=total_observed,
                degrees_of_freedom=df,
                chi_square_stat=chi2,
                p_value=p_val,
                alpha=eff_alpha,
                srm_detected=False,
                status_code="INSUFFICIENT_SAMPLES_FOR_SRM",
                arm_deviations=deviations,
            )

        srm_hit = p_val < eff_alpha
        return SrmCheckResult(
            experiment_id=experiment_id,
            total_observed=total_observed,
            degrees_of_freedom=df,
            chi_square_stat=chi2,
            p_value=p_val,
            alpha=eff_alpha,
            srm_detected=srm_hit,
            status_code="SRM_DETECTED" if srm_hit else "TRAFFIC_BALANCED",
            arm_deviations=deviations,
        )

    def compare_rates_welford(
        self,
        control_series: Iterable[float],
        treatment_series: Iterable[float],
        metric_name: str = "noshow_rate",
    ) -> WelfordComparisonResult:
        ctrl = welford_online_stats(control_series, metric_name=metric_name, eps=self.variance_eps)
        trt = welford_online_stats(treatment_series, metric_name=metric_name, eps=self.variance_eps)
        delta_mean = trt.mean - ctrl.mean

        if ctrl.sample_count == 0 or trt.sample_count == 0:
            return WelfordComparisonResult(
                metric_name=metric_name,
                control_stats=ctrl,
                treatment_stats=trt,
                delta_mean=0.0,
                z_score=0.0,
                p_value_two_sided=1.0,
                status_code="EMPTY_ARM_STREAM",
            )

        if ctrl.zero_variance and trt.zero_variance:
            return WelfordComparisonResult(
                metric_name=metric_name,
                control_stats=ctrl,
                treatment_stats=trt,
                delta_mean=delta_mean,
                z_score=0.0,
                p_value_two_sided=1.0,
                status_code="ZERO_VARIANCE_METRIC",
            )

        se_sq = (ctrl.sample_variance / ctrl.sample_count) + (trt.sample_variance / trt.sample_count)
        se = math.sqrt(se_sq + self.variance_eps)
        z_score = delta_mean / se
        p_val = min(1.0, max(0.0, math.erfc(abs(z_score) / math.sqrt(2.0))))
        return WelfordComparisonResult(
            metric_name=metric_name,
            control_stats=ctrl,
            treatment_stats=trt,
            delta_mean=delta_mean,
            z_score=z_score,
            p_value_two_sided=p_val,
            status_code="OK",
        )
