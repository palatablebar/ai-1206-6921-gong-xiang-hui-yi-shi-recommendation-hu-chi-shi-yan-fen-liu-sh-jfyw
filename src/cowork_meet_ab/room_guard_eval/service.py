from __future__ import annotations

import math
from typing import Iterable, Sequence

from .contracts import (
    GuardEvalInput,
    GuardEvalResult,
    GuardPolicyConfig,
    TemperatureCalibrationReport,
)


def temperature_scaled_softmax(logits: Iterable[float], temperature: float = 1.0) -> list[float]:
    if temperature <= 0.0 or not math.isfinite(temperature):
        raise ValueError(f"temperature must be positive finite, got {temperature}")
    scaled = [float(x) / temperature for x in logits]
    if not scaled:
        raise ValueError("logits must be non-empty")
    if any(not math.isfinite(v) for v in scaled):
        raise ValueError("logits contain non-finite values")
    peak = max(scaled)
    exps = [math.exp(v - peak) for v in scaled]
    denom = math.fsum(exps)
    if denom <= 0.0:
        return [1.0 / len(scaled)] * len(scaled)
    return [e / denom for e in exps]


def helmholtz_free_energy(logits: Iterable[float], temperature: float = 1.0) -> float:
    """Computes Helmholtz free energy F(x) = -T * log(sum(exp(logit_i / T)))."""
    if temperature <= 0.0 or not math.isfinite(temperature):
        raise ValueError(f"temperature must be positive finite, got {temperature}")
    scaled = [float(x) / temperature for x in logits]
    if not scaled:
        raise ValueError("logits must be non-empty")
    if any(not math.isfinite(v) for v in scaled):
        raise ValueError("logits contain non-finite values")
    peak = max(scaled)
    lse = peak + math.log(math.fsum(math.exp(v - peak) for v in scaled))
    return -temperature * lse


def compute_ece(
    probabilities: Sequence[Sequence[float]],
    labels: Sequence[int],
    n_bins: int = 10,
) -> float:
    """Computes Expected Calibration Error (ECE) across equal-width confidence bins."""
    if len(probabilities) != len(labels):
        raise ValueError("probabilities and labels must have equal length")
    if not probabilities:
        return 0.0
    bin_counts = [0] * n_bins
    bin_conf_sums = [0.0] * n_bins
    bin_acc_sums = [0.0] * n_bins
    total = len(probabilities)

    for probs, label in zip(probabilities, labels):
        if not probs:
            continue
        best_idx = max(range(len(probs)), key=lambda idx: probs[idx])
        conf = max(0.0, min(1.0, float(probs[best_idx])))
        correct = 1.0 if best_idx == label else 0.0
        bin_idx = min(n_bins - 1, int(conf * n_bins))
        bin_counts[bin_idx] += 1
        bin_conf_sums[bin_idx] += conf
        bin_acc_sums[bin_idx] += correct

    ece = 0.0
    for count, conf_sum, acc_sum in zip(bin_counts, bin_conf_sums, bin_acc_sums):
        if count > 0:
            avg_conf = conf_sum / count
            avg_acc = acc_sum / count
            ece += (count / total) * abs(avg_acc - avg_conf)
    return ece


class RoomGuardEvalService:
    """Evaluates out-of-distribution (OOD) risk via Helmholtz free energy and isolates contaminated traffic."""

    def __init__(self, policy: GuardPolicyConfig | None = None) -> None:
        self.policy = policy or GuardPolicyConfig()

    def calibrate_temperature(
        self,
        logits_batch: Sequence[Sequence[float]],
        labels: Sequence[int],
        candidate_temperatures: Sequence[float] | None = None,
    ) -> TemperatureCalibrationReport:
        if len(logits_batch) != len(labels) or not logits_batch:
            raise ValueError("logits_batch and labels must be non-empty and match in length")

        def _nll(temp: float) -> float:
            loss_sum = 0.0
            for logits, label in zip(logits_batch, labels):
                probs = temperature_scaled_softmax(logits, temperature=temp)
                p = max(1e-15, probs[label])
                loss_sum -= math.log(p)
            return loss_sum / len(logits_batch)

        grid = candidate_temperatures or [0.5 + 0.1 * i for i in range(46)]
        best_temp = 1.0
        best_nll = float("inf")
        for temp in grid:
            if temp <= 0.0:
                continue
            nll = _nll(temp)
            if nll < best_nll:
                best_nll = nll
                best_temp = float(temp)

        probs_before = [temperature_scaled_softmax(row, temperature=1.0) for row in logits_batch]
        probs_after = [temperature_scaled_softmax(row, temperature=best_temp) for row in logits_batch]
        return TemperatureCalibrationReport(
            optimal_temperature=best_temp,
            ece_before=compute_ece(probs_before, labels),
            ece_after=compute_ece(probs_after, labels),
            nll_before=_nll(1.0),
            nll_after=best_nll,
            sample_count=len(logits_batch),
        )

    def evaluate_request(
        self,
        item: GuardEvalInput,
        policy_override: GuardPolicyConfig | None = None,
    ) -> GuardEvalResult:
        cfg = policy_override or self.policy
        reasons: list[str] = []

        if item.campus_id not in cfg.allowed_campuses:
            reasons.append("CROSS_REGION_CAMPUS_ISOLATED")
        if item.requester_tier in cfg.blocked_requester_tiers:
            reasons.append("TRAFFIC_CONTAMINATION_ISOLATED")
        if item.attendee_count <= 0 or item.attendee_count > cfg.max_headcount_allowed:
            reasons.append("HEADCOUNT_OOD_ISOLATED")
        if item.duration_minutes < cfg.min_duration_minutes or item.duration_minutes > cfg.max_duration_minutes:
            reasons.append("DURATION_OOD_ISOLATED")
        if item.lead_time_hours < 0.0 or item.lead_time_hours > cfg.max_lead_time_hours:
            reasons.append("LEAD_TIME_OOD_ISOLATED")
        if item.requester_noshow_rate > cfg.max_requester_noshow_rate:
            reasons.append("EXTREME_NOSHOW_RISK_ISOLATED")

        if not item.candidate_logits:
            reasons.append("EMPTY_CANDIDATE_LOGITS_OOD")
            return GuardEvalResult(
                request_id=item.request_id,
                accepted_for_experiment=False,
                isolation_action="ISOLATE_TO_BASELINE",
                calibrated_probs=(),
                max_confidence=0.0,
                free_energy=0.0,
                energy_threshold=cfg.free_energy_threshold,
                temperature_used=cfg.temperature,
                reason_codes=tuple(reasons),
            )

        probs = temperature_scaled_softmax(item.candidate_logits, temperature=cfg.temperature)
        free_energy = helmholtz_free_energy(item.candidate_logits, temperature=cfg.temperature)
        max_conf = max(probs)

        if free_energy > cfg.free_energy_threshold:
            reasons.append("HIGH_FREE_ENERGY_OOD")

        accepted = len(reasons) == 0
        if accepted:
            reasons.append("IN_DISTRIBUTION_ACCEPTED")
            action = "ADMIT_TO_EXPERIMENT"
        else:
            action = "ISOLATE_TO_BASELINE"

        return GuardEvalResult(
            request_id=item.request_id,
            accepted_for_experiment=accepted,
            isolation_action=action,
            calibrated_probs=tuple(probs),
            max_confidence=max_conf,
            free_energy=free_energy,
            energy_threshold=cfg.free_energy_threshold,
            temperature_used=cfg.temperature,
            reason_codes=tuple(reasons),
        )
