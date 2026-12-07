from __future__ import annotations

import math
from typing import Iterable

from .contracts import (
    CohortConversionInput,
    LogitCalibrationSummary,
    UpliftEvaluationResult,
    WilsonInterval,
)


def shifted_logsumexp(logits: Iterable[float]) -> float:
    """Computes log(sum(exp(x_i))) safely using max-shift translation."""
    vals = [float(x) for x in logits]
    if not vals:
        raise ValueError("logits must be non-empty for shifted_logsumexp")
    if any(not math.isfinite(x) for x in vals):
        raise ValueError("logits contain non-finite values")
    peak = max(vals)
    acc = math.fsum(math.exp(x - peak) for x in vals)
    return peak + math.log(acc)


def shifted_softmax(logits: Iterable[float]) -> list[float]:
    """Computes overflow/underflow-safe softmax probabilities via max-shift."""
    vals = [float(x) for x in logits]
    if not vals:
        raise ValueError("logits must be non-empty for shifted_softmax")
    if any(not math.isfinite(x) for x in vals):
        raise ValueError("logits contain non-finite values")
    peak = max(vals)
    exps = [math.exp(x - peak) for x in vals]
    denom = math.fsum(exps)
    if denom <= 0.0 or not math.isfinite(denom):
        uniform = 1.0 / len(vals)
        return [uniform for _ in vals]
    return [e / denom for e in exps]


def wilson_confidence_interval(successes: int, total: int, z: float = 1.959963984540054) -> WilsonInterval:
    """Computes Wilson score interval with empty-arm zero guard."""
    if total <= 0:
        return WilsonInterval(rate=0.0, lower=0.0, upper=0.0)
    clamped = max(0, min(successes, total))
    p_hat = clamped / total
    z2 = z * z
    denom = 1.0 + z2 / total
    center = (p_hat + z2 / (2.0 * total)) / denom
    margin = (z * math.sqrt((p_hat * (1.0 - p_hat) + z2 / (4.0 * total)) / total)) / denom
    return WilsonInterval(
        rate=p_hat,
        lower=max(0.0, center - margin),
        upper=min(1.0, center + margin),
    )


class RoomUpliftEvalService:
    """Evaluates meeting room conversion uplift with max-shifted LogSumExp and degenerate-bucket guards."""

    def __init__(self, confidence_z: float = 1.959963984540054, min_control_rate: float = 1e-12) -> None:
        self.confidence_z = confidence_z
        self.min_control_rate = min_control_rate

    def summarize_logits(self, arm_name: str, logits: Iterable[float]) -> LogitCalibrationSummary | None:
        vals = [float(v) for v in logits]
        if not vals:
            return None
        lse = shifted_logsumexp(vals)
        probs = shifted_softmax(vals)
        entropy = -math.fsum(p * math.log(max(p, 1e-300)) for p in probs)
        return LogitCalibrationSummary(
            arm_name=arm_name,
            sample_count=len(vals),
            logsumexp_value=lse,
            mean_top_probability=max(probs),
            entropy_mean=entropy,
            status_code="OK",
        )

    def evaluate_cohort(self, cohort: CohortConversionInput) -> UpliftEvaluationResult:
        if cohort.control_requests < 0 or cohort.treatment_requests < 0:
            raise ValueError("request counts cannot be negative")
        if cohort.control_bookings < 0 or cohort.treatment_bookings < 0:
            raise ValueError("booking counts cannot be negative")
        if cohort.control_bookings > cohort.control_requests or cohort.treatment_bookings > cohort.treatment_requests:
            raise ValueError("bookings cannot exceed requests in cohort")

        statuses: list[str] = []
        degenerate = False

        if cohort.control_requests == 0:
            statuses.append("EMPTY_CONTROL_ARM")
            degenerate = True
        if cohort.treatment_requests == 0:
            statuses.append("EMPTY_TREATMENT_ARM")
            degenerate = True

        ctrl_ci = wilson_confidence_interval(cohort.control_bookings, cohort.control_requests, z=self.confidence_z)
        trt_ci = wilson_confidence_interval(cohort.treatment_bookings, cohort.treatment_requests, z=self.confidence_z)
        ctrl_rate = ctrl_ci.rate
        trt_rate = trt_ci.rate
        abs_uplift = trt_rate - ctrl_rate if not degenerate else 0.0

        rel_uplift: float | None
        if degenerate:
            rel_uplift = None
        elif ctrl_rate <= self.min_control_rate:
            statuses.append("ZERO_CONVERSION_CONTROL")
            rel_uplift = None
            degenerate = True
        else:
            rel_uplift = abs_uplift / ctrl_rate

        if cohort.control_requests == 0 or cohort.treatment_requests == 0:
            z_score = 0.0
            p_value = 1.0
        else:
            total_req = cohort.control_requests + cohort.treatment_requests
            total_book = cohort.control_bookings + cohort.treatment_bookings
            pooled = total_book / total_req
            if pooled <= 0.0:
                statuses.append("DEGENERATE_ZERO_VARIANCE")
                degenerate = True
                z_score = 0.0
                p_value = 1.0
            elif pooled >= 1.0:
                statuses.append("DEGENERATE_FULL_CONVERSION")
                degenerate = True
                z_score = 0.0
                p_value = 1.0
            else:
                se = math.sqrt(
                    pooled * (1.0 - pooled) * (1.0 / cohort.control_requests + 1.0 / cohort.treatment_requests)
                )
                if se <= 1e-15:
                    statuses.append("DEGENERATE_ZERO_SE")
                    degenerate = True
                    z_score = 0.0
                    p_value = 1.0
                else:
                    z_score = (trt_rate - ctrl_rate) / se
                    p_value = min(1.0, max(0.0, math.erfc(abs(z_score) / math.sqrt(2.0))))

        if not statuses:
            statuses.append("OK")

        ctrl_logit_summary = self.summarize_logits("control", cohort.control_logits)
        trt_logit_summary = self.summarize_logits("treatment", cohort.treatment_logits)

        return UpliftEvaluationResult(
            cohort_id=cohort.cohort_id,
            control_rate=ctrl_rate,
            treatment_rate=trt_rate,
            absolute_uplift=abs_uplift,
            relative_uplift=rel_uplift,
            z_score=z_score,
            p_value_two_sided=p_value,
            control_ci=ctrl_ci,
            treatment_ci=trt_ci,
            control_logit_summary=ctrl_logit_summary,
            treatment_logit_summary=trt_logit_summary,
            status_codes=tuple(statuses),
            degenerate=degenerate,
        )

    def evaluate_cohorts_batch(self, cohorts: list[CohortConversionInput]) -> list[UpliftEvaluationResult]:
        return [self.evaluate_cohort(cohort) for cohort in cohorts]
