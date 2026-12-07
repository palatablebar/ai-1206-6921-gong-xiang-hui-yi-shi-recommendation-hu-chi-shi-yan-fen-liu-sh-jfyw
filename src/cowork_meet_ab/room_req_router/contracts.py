from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ProjectionMode(str, Enum):
    NONE = "none"
    HDMI_SCREEN = "hdmi_screen"
    WIRELESS_CAST = "wireless_cast"
    DUAL_4K_VC = "dual_4k_vc"


class RoomSizeTier(str, Enum):
    FOCUS_POD = "focus_pod"
    HUDDLE_S = "huddle_s"
    BOARDROOM_M = "boardroom_m"
    TOWNHALL_L = "townhall_l"


PROJECTION_ALIASES: dict[str, ProjectionMode] = {
    "none": ProjectionMode.NONE,
    "no": ProjectionMode.NONE,
    "无": ProjectionMode.NONE,
    "无投屏": ProjectionMode.NONE,
    "hdmi": ProjectionMode.HDMI_SCREEN,
    "hdmi_screen": ProjectionMode.HDMI_SCREEN,
    "wired": ProjectionMode.HDMI_SCREEN,
    "有线投屏": ProjectionMode.HDMI_SCREEN,
    "投影": ProjectionMode.HDMI_SCREEN,
    "wireless": ProjectionMode.WIRELESS_CAST,
    "wireless_cast": ProjectionMode.WIRELESS_CAST,
    "cast": ProjectionMode.WIRELESS_CAST,
    "无线投屏": ProjectionMode.WIRELESS_CAST,
    "投屏": ProjectionMode.WIRELESS_CAST,
    "vc": ProjectionMode.DUAL_4K_VC,
    "dual_4k_vc": ProjectionMode.DUAL_4K_VC,
    "4k": ProjectionMode.DUAL_4K_VC,
    "视频会议": ProjectionMode.DUAL_4K_VC,
    "双屏4k": ProjectionMode.DUAL_4K_VC,
}

BOOLEAN_TRUE_LITERALS = {"1", "true", "yes", "y", "是", "需要", "on"}
BOOLEAN_FALSE_LITERALS = {"0", "false", "no", "n", "否", "不需要", "off", ""}


@dataclass(frozen=True)
class RawRoomRequest:
    request_id: str
    requester_id: str
    campus_id: str
    floor_zone: str = "F1"
    attendee_count: Any = 4
    duration_minutes: Any = 30
    projection_mode: Any = "wireless_cast"
    video_conf_required: Any = False
    whiteboard_needed: Any = False
    accessibility_needed: Any = False
    slot_start_utc: str = ""
    dept_code: str = "GENERAL"
    requester_tier: str = "standard_staff"
    lead_time_hours: float = 2.0
    requester_noshow_rate: float = 0.03
    batch_key: str = ""

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> RawRoomRequest:
        return cls(
            request_id=str(payload.get("request_id", "")),
            requester_id=str(payload.get("requester_id", "")),
            campus_id=str(payload.get("campus_id", "")),
            floor_zone=str(payload.get("floor_zone", "F1")),
            attendee_count=payload.get("attendee_count", 4),
            duration_minutes=payload.get("duration_minutes", 30),
            projection_mode=payload.get("projection_mode", "wireless_cast"),
            video_conf_required=payload.get("video_conf_required", False),
            whiteboard_needed=payload.get("whiteboard_needed", False),
            accessibility_needed=payload.get("accessibility_needed", False),
            slot_start_utc=str(payload.get("slot_start_utc", "")),
            dept_code=str(payload.get("dept_code", "GENERAL")),
            requester_tier=str(payload.get("requester_tier", "standard_staff")),
            lead_time_hours=float(payload.get("lead_time_hours", 2.0)),
            requester_noshow_rate=float(payload.get("requester_noshow_rate", 0.03)),
            batch_key=str(payload.get("batch_key") or payload.get("batch_id") or ""),
        )


@dataclass(frozen=True)
class CleanedRoomRequest:
    request_id: str
    requester_id: str
    campus_id: str
    floor_zone: str
    attendee_count: int
    duration_minutes: int
    projection_mode: ProjectionMode
    room_size_tier: RoomSizeTier
    video_conf_required: bool
    whiteboard_needed: bool
    accessibility_needed: bool
    slot_start_utc: str
    dept_code: str
    requester_tier: str
    lead_time_hours: float
    requester_noshow_rate: float
    valid: bool
    diagnostic_codes: tuple[str, ...] = field(default_factory=tuple)
    batch_key: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "requester_id": self.requester_id,
            "campus_id": self.campus_id,
            "floor_zone": self.floor_zone,
            "attendee_count": self.attendee_count,
            "duration_minutes": self.duration_minutes,
            "projection_mode": self.projection_mode.value,
            "room_size_tier": self.room_size_tier.value,
            "video_conf_required": self.video_conf_required,
            "whiteboard_needed": self.whiteboard_needed,
            "accessibility_needed": self.accessibility_needed,
            "slot_start_utc": self.slot_start_utc,
            "dept_code": self.dept_code,
            "requester_tier": self.requester_tier,
            "lead_time_hours": self.lead_time_hours,
            "requester_noshow_rate": self.requester_noshow_rate,
            "valid": self.valid,
            "diagnostic_codes": list(self.diagnostic_codes),
            "batch_key": self.batch_key,
        }


SUPPORTED_HASH_UNITS: frozenset[str] = frozenset(
    {
        "requester_id",
        "request_id",
        "campus_dept",
        "campus_id",
        "campus_time_cell",
        "campus_floor_time_cell",
        "campus_room_tier_time_cell",
        "batch_key",
    }
)


@dataclass(frozen=True)
class LayerHashSpec:
    layer_id: str
    salt: str
    total_buckets: int = 1000
    hash_unit: str = "requester_id"
    time_cell_minutes: int = 30
    slot_time_utc: str = ""

    def __post_init__(self) -> None:
        if self.total_buckets <= 0:
            raise ValueError("total_buckets must be positive")
        if self.hash_unit not in SUPPORTED_HASH_UNITS:
            raise ValueError(f"unsupported hash_unit: {self.hash_unit}")
        if self.time_cell_minutes <= 0:
            raise ValueError("time_cell_minutes must be positive")


@dataclass(frozen=True)
class BucketAllocation:
    layer_id: str
    hash_unit: str
    entity_key: str
    bucket: int
    total_buckets: int
    digest_prefix: str
    normalized_unit_value: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "hash_unit": self.hash_unit,
            "entity_key": self.entity_key,
            "bucket": self.bucket,
            "total_buckets": self.total_buckets,
            "digest_prefix": self.digest_prefix,
            "normalized_unit_value": self.normalized_unit_value,
        }
