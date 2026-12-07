from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ArmTrafficSample:
    arm_id: str
    observed_count: int
    expected_ratio: float

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ArmTrafficSample:
        return cls(
            arm_id=str(raw["arm_id"]),
            observed_count=int(raw["observed_count"]),
            expected_ratio=float(raw["expected_ratio"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "observed_count": self.observed_count,
            "expected_ratio": self.expected_ratio,
        }


@dataclass(frozen=True)
class SrmCheckResult:
    experiment_id: str
    total_observed: int
    degrees_of_freedom: int
    chi_square_stat: float
    p_value: float
    alpha: float
    srm_detected: bool
    status_code: str
    arm_deviations: dict[str, dict[str, float]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "total_observed": self.total_observed,
            "degrees_of_freedom": self.degrees_of_freedom,
            "chi_square_stat": self.chi_square_stat,
            "p_value": self.p_value,
            "alpha": self.alpha,
            "srm_detected": self.srm_detected,
            "status_code": self.status_code,
            "arm_deviations": self.arm_deviations,
        }


@dataclass(frozen=True)
class WelfordStreamStats:
    metric_name: str
    sample_count: int
    mean: float
    m2: float
    sample_variance: float
    population_variance: float
    std_dev: float
    zero_variance: bool
    status_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric_name": self.metric_name,
            "sample_count": self.sample_count,
            "mean": self.mean,
            "m2": self.m2,
            "sample_variance": self.sample_variance,
            "population_variance": self.population_variance,
            "std_dev": self.std_dev,
            "zero_variance": self.zero_variance,
            "status_code": self.status_code,
        }


@dataclass(frozen=True)
class WelfordComparisonResult:
    metric_name: str
    control_stats: WelfordStreamStats
    treatment_stats: WelfordStreamStats
    delta_mean: float
    z_score: float
    p_value_two_sided: float
    status_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric_name": self.metric_name,
            "control_stats": self.control_stats.to_dict(),
            "treatment_stats": self.treatment_stats.to_dict(),
            "delta_mean": self.delta_mean,
            "z_score": self.z_score,
            "p_value_two_sided": self.p_value_two_sided,
            "status_code": self.status_code,
        }
