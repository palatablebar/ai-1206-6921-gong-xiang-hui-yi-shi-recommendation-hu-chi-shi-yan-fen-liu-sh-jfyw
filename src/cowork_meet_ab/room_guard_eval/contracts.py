from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class GuardPolicyConfig:
    allowed_campuses: tuple[str, ...] = ("BJ-HQ", "SH-PUDONG", "SZ-NANSHAN", "HZ-XIHU", "CD-GAOXIN")
    blocked_requester_tiers: tuple[str, ...] = ("external_bot", "shadow_replay")
    temperature: float = 1.45
    free_energy_threshold: float = -2.35
    max_headcount_allowed: int = 500
    min_duration_minutes: int = 15
    max_duration_minutes: int = 480
    max_lead_time_hours: float = 720.0
    max_requester_noshow_rate: float = 0.85

    @classmethod
    def from_dict(cls, raw: dict[str, Any], allowed_campuses: list[str] | None = None) -> GuardPolicyConfig:
        campuses = tuple(
            str(c).upper()
            for c in (allowed_campuses if allowed_campuses is not None else raw.get("allowed_campuses", cls.allowed_campuses))
        )
        blocked = tuple(str(t).lower() for t in raw.get("blocked_requester_tiers", cls.blocked_requester_tiers))
        return cls(
            allowed_campuses=campuses,
            blocked_requester_tiers=blocked,
            temperature=float(raw.get("temperature", 1.45)),
            free_energy_threshold=float(raw.get("free_energy_threshold", -2.35)),
            max_headcount_allowed=int(raw.get("max_headcount_allowed", 500)),
            min_duration_minutes=int(raw.get("min_duration_minutes", 15)),
            max_duration_minutes=int(raw.get("max_duration_minutes", 480)),
            max_lead_time_hours=float(raw.get("max_lead_time_hours", 720.0)),
            max_requester_noshow_rate=float(raw.get("max_requester_noshow_rate", 0.85)),
        )


@dataclass(frozen=True)
class GuardEvalInput:
    request_id: str
    campus_id: str
    requester_tier: str
    attendee_count: int
    duration_minutes: int
    lead_time_hours: float
    requester_noshow_rate: float
    candidate_logits: tuple[float, ...] = (5.8, 1.4, -0.3, -1.0)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> GuardEvalInput:
        logits = raw.get("candidate_logits", (5.8, 1.4, -0.3, -1.0))
        return cls(
            request_id=str(raw.get("request_id", "")),
            campus_id=str(raw.get("campus_id", "")).strip().upper(),
            requester_tier=str(raw.get("requester_tier", "standard_staff")).strip().lower(),
            attendee_count=int(raw.get("attendee_count", 4)),
            duration_minutes=int(raw.get("duration_minutes", 30)),
            lead_time_hours=float(raw.get("lead_time_hours", 2.0)),
            requester_noshow_rate=float(raw.get("requester_noshow_rate", 0.03)),
            candidate_logits=tuple(float(v) for v in logits),
        )


@dataclass(frozen=True)
class GuardEvalResult:
    request_id: str
    accepted_for_experiment: bool
    isolation_action: str
    calibrated_probs: tuple[float, ...]
    max_confidence: float
    free_energy: float
    energy_threshold: float
    temperature_used: float
    reason_codes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "accepted_for_experiment": self.accepted_for_experiment,
            "isolation_action": self.isolation_action,
            "calibrated_probs": list(self.calibrated_probs),
            "max_confidence": self.max_confidence,
            "free_energy": self.free_energy,
            "energy_threshold": self.energy_threshold,
            "temperature_used": self.temperature_used,
            "reason_codes": list(self.reason_codes),
        }


@dataclass(frozen=True)
class TemperatureCalibrationReport:
    optimal_temperature: float
    ece_before: float
    ece_after: float
    nll_before: float
    nll_after: float
    sample_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "optimal_temperature": self.optimal_temperature,
            "ece_before": self.ece_before,
            "ece_after": self.ece_after,
            "nll_before": self.nll_before,
            "nll_after": self.nll_after,
            "sample_count": self.sample_count,
        }
