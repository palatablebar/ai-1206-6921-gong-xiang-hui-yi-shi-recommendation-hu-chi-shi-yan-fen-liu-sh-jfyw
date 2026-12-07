from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class BreakerState(str, Enum):
    CLOSED = "CLOSED"
    WATCHING = "WATCHING"
    OPEN_ROLLED_BACK = "OPEN_ROLLED_BACK"
    HALF_OPEN_PROBE = "HALF_OPEN_PROBE"


class BreakerAction(str, Enum):
    KEEP_RUNNING = "KEEP_RUNNING"
    ENTER_WATCH = "ENTER_WATCH"
    TRIP_ROLLBACK = "TRIP_ROLLBACK"
    HOLD_BASELINE = "HOLD_BASELINE"
    RECOVER_TO_CLOSED = "RECOVER_TO_CLOSED"


@dataclass(frozen=True)
class GuardrailThresholds:
    max_noshow_rate: float = 0.16
    max_noshow_delta_over_control: float = 0.035
    max_cancel_rate: float = 0.24
    max_overtime_occupancy_rate: float = 0.14
    min_samples_for_trip: int = 80
    consecutive_watch_limit: int = 2
    hard_noshow_cap: float = 0.30

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> GuardrailThresholds:
        return cls(
            max_noshow_rate=float(raw.get("max_noshow_rate", 0.16)),
            max_noshow_delta_over_control=float(raw.get("max_noshow_delta_over_control", 0.035)),
            max_cancel_rate=float(raw.get("max_cancel_rate", 0.24)),
            max_overtime_occupancy_rate=float(raw.get("max_overtime_occupancy_rate", 0.14)),
            min_samples_for_trip=int(raw.get("min_samples_for_trip", 80)),
            consecutive_watch_limit=int(raw.get("consecutive_watch_limit", 2)),
            hard_noshow_cap=float(raw.get("hard_noshow_cap", 0.30)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_noshow_rate": self.max_noshow_rate,
            "max_noshow_delta_over_control": self.max_noshow_delta_over_control,
            "max_cancel_rate": self.max_cancel_rate,
            "max_overtime_occupancy_rate": self.max_overtime_occupancy_rate,
            "min_samples_for_trip": self.min_samples_for_trip,
            "consecutive_watch_limit": self.consecutive_watch_limit,
            "hard_noshow_cap": self.hard_noshow_cap,
        }


@dataclass(frozen=True)
class GuardrailSignal:
    experiment_id: str
    layer_id: str
    sample_count: int
    treatment_noshow_rate: float
    control_noshow_rate: float
    cancel_rate: float
    overtime_occupancy_rate: float
    srm_triggered: bool = False
    z_score: float = 0.0

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> GuardrailSignal:
        return cls(
            experiment_id=str(raw["experiment_id"]),
            layer_id=str(raw.get("layer_id", "layer_room_rank")),
            sample_count=int(raw["sample_count"]),
            treatment_noshow_rate=float(raw["treatment_noshow_rate"]),
            control_noshow_rate=float(raw.get("control_noshow_rate", 0.0)),
            cancel_rate=float(raw.get("cancel_rate", 0.0)),
            overtime_occupancy_rate=float(raw.get("overtime_occupancy_rate", 0.0)),
            srm_triggered=bool(raw.get("srm_triggered", False)),
            z_score=float(raw.get("z_score", 0.0)),
        )


@dataclass(frozen=True)
class BreakerSnapshot:
    experiment_id: str
    state: BreakerState
    consecutive_breaches: int
    last_config_hash: str
    last_reason_codes: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class BreakerVerdict:
    experiment_id: str
    layer_id: str
    previous_state: BreakerState
    next_state: BreakerState
    action: BreakerAction
    should_rollback: bool
    reason_codes: tuple[str, ...]
    breach_margins: dict[str, float]
    config_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "layer_id": self.layer_id,
            "previous_state": self.previous_state.value,
            "next_state": self.next_state.value,
            "action": self.action.value,
            "should_rollback": self.should_rollback,
            "reason_codes": list(self.reason_codes),
            "breach_margins": self.breach_margins,
            "config_hash": self.config_hash,
        }
