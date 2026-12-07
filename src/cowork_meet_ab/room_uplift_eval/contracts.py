from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class CohortConversionInput:
    cohort_id: str
    control_requests: int
    control_bookings: int
    treatment_requests: int
    treatment_bookings: int
    control_logits: tuple[float, ...] = field(default_factory=tuple)
    treatment_logits: tuple[float, ...] = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> CohortConversionInput:
        return cls(
            cohort_id=str(raw["cohort_id"]),
            control_requests=int(raw["control_requests"]),
            control_bookings=int(raw["control_bookings"]),
            treatment_requests=int(raw["treatment_requests"]),
            treatment_bookings=int(raw["treatment_bookings"]),
            control_logits=tuple(float(v) for v in raw.get("control_logits", ())),
            treatment_logits=tuple(float(v) for v in raw.get("treatment_logits", ())),
        )


@dataclass(frozen=True)
class WilsonInterval:
    rate: float
    lower: float
    upper: float

    def to_dict(self) -> dict[str, float]:
        return {
            "rate": self.rate,
            "lower": self.lower,
            "upper": self.upper,
        }


@dataclass(frozen=True)
class LogitCalibrationSummary:
    arm_name: str
    sample_count: int
    logsumexp_value: float
    mean_top_probability: float
    entropy_mean: float
    status_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_name": self.arm_name,
            "sample_count": self.sample_count,
            "logsumexp_value": self.logsumexp_value,
            "mean_top_probability": self.mean_top_probability,
            "entropy_mean": self.entropy_mean,
            "status_code": self.status_code,
        }


@dataclass(frozen=True)
class UpliftEvaluationResult:
    cohort_id: str
    control_rate: float
    treatment_rate: float
    absolute_uplift: float
    relative_uplift: float | None
    z_score: float
    p_value_two_sided: float
    control_ci: WilsonInterval
    treatment_ci: WilsonInterval
    control_logit_summary: LogitCalibrationSummary | None
    treatment_logit_summary: LogitCalibrationSummary | None
    status_codes: tuple[str, ...]
    degenerate: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "cohort_id": self.cohort_id,
            "control_rate": self.control_rate,
            "treatment_rate": self.treatment_rate,
            "absolute_uplift": self.absolute_uplift,
            "relative_uplift": self.relative_uplift,
            "z_score": self.z_score,
            "p_value_two_sided": self.p_value_two_sided,
            "control_ci": self.control_ci.to_dict(),
            "treatment_ci": self.treatment_ci.to_dict(),
            "control_logit_summary": self.control_logit_summary.to_dict() if self.control_logit_summary else None,
            "treatment_logit_summary": self.treatment_logit_summary.to_dict() if self.treatment_logit_summary else None,
            "status_codes": list(self.status_codes),
            "degenerate": self.degenerate,
        }
