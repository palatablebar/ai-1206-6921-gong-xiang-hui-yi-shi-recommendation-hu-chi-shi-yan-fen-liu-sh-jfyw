from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any

from .contracts import (
    BOOLEAN_FALSE_LITERALS,
    BOOLEAN_TRUE_LITERALS,
    PROJECTION_ALIASES,
    BucketAllocation,
    CleanedRoomRequest,
    LayerHashSpec,
    ProjectionMode,
    RawRoomRequest,
    RoomSizeTier,
)

INT_EXTRACT_RE = re.compile(r"^\s*([+-]?\d+)\s*(?:人|位|seats?|mins?|minutes?|分钟)?\s*$", re.IGNORECASE)


def parse_utc_epoch(timestamp_str: str) -> float:
    """Parses ISO-8601 timestamps (Z or explicit offset) into UTC epoch seconds."""
    text = str(timestamp_str or "").strip()
    if not text:
        raise ValueError("empty utc timestamp")
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).timestamp()


def align_epoch_to_cell(epoch: float, cell_minutes: int) -> int:
    """Floors a UTC epoch to the nearest aligned time-cell boundary."""
    cell_seconds = max(1, int(cell_minutes)) * 60
    return int(epoch // cell_seconds * cell_seconds)


def aligned_cell_iso(timestamp_str: str, cell_minutes: int) -> str:
    """Returns the UTC ISO label of the time cell containing ``timestamp_str``."""
    epoch = parse_utc_epoch(timestamp_str)
    aligned = align_epoch_to_cell(epoch, cell_minutes)
    return datetime.fromtimestamp(aligned, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_time_cell_label(cleaned: CleanedRoomRequest, cell_minutes: int, slot_time_utc: str = "") -> str:
    raw_slot = slot_time_utc or cleaned.slot_start_utc
    if raw_slot:
        try:
            return aligned_cell_iso(raw_slot, cell_minutes)
        except (ValueError, TypeError):
            pass
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_text(raw: Any) -> str:
    text = unicodedata.normalize("NFKC", str(raw or "")).strip()
    return re.sub(r"\s+", " ", text)


def _parse_int_field(raw: Any, field_name: str) -> tuple[int | None, str | None]:
    if isinstance(raw, bool):
        return None, f"INVALID_{field_name.upper()}"
    if isinstance(raw, int):
        return raw, None
    if isinstance(raw, float):
        if raw.is_integer():
            return int(raw), None
        return None, f"NON_INTEGER_{field_name.upper()}"
    text = _normalize_text(raw)
    if not text:
        return None, f"MISSING_{field_name.upper()}"
    match = INT_EXTRACT_RE.match(text)
    if not match:
        return None, f"INVALID_{field_name.upper()}"
    return int(match.group(1)), None


def _parse_bool_field(raw: Any) -> tuple[bool, bool]:
    if isinstance(raw, bool):
        return raw, True
    if isinstance(raw, (int, float)) and raw in (0, 1):
        return bool(raw), True
    norm = _normalize_text(raw).lower()
    if norm in BOOLEAN_TRUE_LITERALS:
        return True, True
    if norm in BOOLEAN_FALSE_LITERALS:
        return False, True
    return False, False


def _infer_room_size_tier(attendee_count: int) -> RoomSizeTier:
    if attendee_count <= 3:
        return RoomSizeTier.FOCUS_POD
    if attendee_count <= 8:
        return RoomSizeTier.HUDDLE_S
    if attendee_count <= 20:
        return RoomSizeTier.BOARDROOM_M
    return RoomSizeTier.TOWNHALL_L


class RoomReqRouterService:
    """Normalizes meeting room booking requests and performs deterministic SHA-256 salted bucketing."""

    def __init__(self, max_capacity: int = 500, min_duration: int = 15, max_duration: int = 480) -> None:
        self.max_capacity = max_capacity
        self.min_duration = min_duration
        self.max_duration = max_duration

    def clean_request(self, raw: RawRoomRequest | dict[str, Any]) -> CleanedRoomRequest:
        req = raw if isinstance(raw, RawRoomRequest) else RawRoomRequest.from_dict(raw)
        diagnostics: list[str] = []

        req_id = _normalize_text(req.request_id)
        if not req_id:
            diagnostics.append("MISSING_REQUEST_ID")
        requester_id = _normalize_text(req.requester_id)
        if not requester_id:
            diagnostics.append("MISSING_REQUESTER_ID")
        campus_id = _normalize_text(req.campus_id).upper()
        if not campus_id:
            diagnostics.append("MISSING_CAMPUS_ID")
        floor_zone = _normalize_text(req.floor_zone).upper() or "F1"
        dept_code = _normalize_text(req.dept_code).upper() or "GENERAL"
        requester_tier = _normalize_text(req.requester_tier).lower() or "standard_staff"

        attendees, att_err = _parse_int_field(req.attendee_count, "attendee_count")
        if att_err is not None or attendees is None:
            diagnostics.append(att_err or "INVALID_ATTENDEE_COUNT")
            attendees = 1
        elif attendees <= 0 or attendees > self.max_capacity:
            diagnostics.append("CAPACITY_OUT_OF_RANGE")
            attendees = max(1, min(attendees, self.max_capacity))

        duration, dur_err = _parse_int_field(req.duration_minutes, "duration_minutes")
        if dur_err is not None or duration is None:
            diagnostics.append(dur_err or "INVALID_DURATION_MINUTES")
            duration = 30
        elif duration < self.min_duration or duration > self.max_duration:
            diagnostics.append("DURATION_OUT_OF_RANGE")
            duration = max(self.min_duration, min(duration, self.max_duration))
        elif duration % 15 != 0:
            diagnostics.append("DURATION_ROUNDED_TO_15M")
            duration = max(self.min_duration, ((duration + 7) // 15) * 15)

        proj_raw = _normalize_text(req.projection_mode).lower()
        proj_mode = PROJECTION_ALIASES.get(proj_raw)
        if proj_mode is None:
            diagnostics.append("UNSUPPORTED_PROJECTION_MODE")
            proj_mode = ProjectionMode.NONE

        vc_req, vc_ok = _parse_bool_field(req.video_conf_required)
        if not vc_ok:
            diagnostics.append("INVALID_VIDEO_CONF_FLAG")
        wb_req, wb_ok = _parse_bool_field(req.whiteboard_needed)
        if not wb_ok:
            diagnostics.append("INVALID_WHITEBOARD_FLAG")
        acc_req, acc_ok = _parse_bool_field(req.accessibility_needed)
        if not acc_ok:
            diagnostics.append("INVALID_ACCESSIBILITY_FLAG")

        if vc_req and proj_mode == ProjectionMode.NONE:
            proj_mode = ProjectionMode.DUAL_4K_VC
            diagnostics.append("PROJECTION_UPGRADED_FOR_VC")

        noshow_rate = float(req.requester_noshow_rate)
        if not (0.0 <= noshow_rate <= 1.0):
            diagnostics.append("INVALID_REQUESTER_NOSHOW_RATE")
            noshow_rate = max(0.0, min(1.0, noshow_rate))

        lead_hours = float(req.lead_time_hours)
        if lead_hours < 0.0:
            diagnostics.append("NEGATIVE_LEAD_TIME")
            lead_hours = 0.0

        blocking_codes = {
            "MISSING_REQUEST_ID",
            "MISSING_REQUESTER_ID",
            "MISSING_CAMPUS_ID",
            "INVALID_ATTENDEE_COUNT",
            "NON_INTEGER_ATTENDEE_COUNT",
            "MISSING_ATTENDEE_COUNT",
            "CAPACITY_OUT_OF_RANGE",
            "INVALID_DURATION_MINUTES",
            "NON_INTEGER_DURATION_MINUTES",
            "MISSING_DURATION_MINUTES",
            "DURATION_OUT_OF_RANGE",
            "UNSUPPORTED_PROJECTION_MODE",
        }
        is_valid = not any(code in blocking_codes for code in diagnostics)

        return CleanedRoomRequest(
            request_id=req_id,
            requester_id=requester_id,
            campus_id=campus_id,
            floor_zone=floor_zone,
            attendee_count=attendees,
            duration_minutes=duration,
            projection_mode=proj_mode,
            room_size_tier=_infer_room_size_tier(attendees),
            video_conf_required=vc_req,
            whiteboard_needed=wb_req,
            accessibility_needed=acc_req,
            slot_start_utc=_normalize_text(req.slot_start_utc),
            dept_code=dept_code,
            requester_tier=requester_tier,
            lead_time_hours=lead_hours,
            requester_noshow_rate=noshow_rate,
            valid=is_valid,
            diagnostic_codes=tuple(diagnostics),
            batch_key=_normalize_text(getattr(req, "batch_key", "")),
        )

    def resolve_hash_entity(
        self,
        cleaned: CleanedRoomRequest,
        hash_unit: str,
        time_cell_minutes: int = 30,
        slot_time_utc: str = "",
    ) -> str:
        if hash_unit == "requester_id":
            return cleaned.requester_id
        if hash_unit == "request_id":
            return cleaned.request_id
        if hash_unit == "campus_id":
            return cleaned.campus_id
        if hash_unit == "campus_dept":
            return f"{cleaned.campus_id}:{cleaned.dept_code}"
        if hash_unit == "batch_key":
            batch = str(getattr(cleaned, "batch_key", "") or "")
            return batch or cleaned.requester_id
        cell_label = resolve_time_cell_label(cleaned, time_cell_minutes, slot_time_utc)
        if hash_unit == "campus_time_cell":
            return f"{cleaned.campus_id}|{cell_label}"
        if hash_unit == "campus_floor_time_cell":
            return f"{cleaned.campus_id}|{cleaned.floor_zone}|{cell_label}"
        if hash_unit == "campus_room_tier_time_cell":
            return f"{cleaned.campus_id}|{cleaned.room_size_tier.value}|{cell_label}"
        raise ValueError(f"unsupported hash_unit: {hash_unit}")

    def compute_bucket(self, cleaned: CleanedRoomRequest, spec: LayerHashSpec) -> BucketAllocation:
        entity_key = self.resolve_hash_entity(
            cleaned,
            spec.hash_unit,
            time_cell_minutes=spec.time_cell_minutes,
            slot_time_utc=spec.slot_time_utc,
        )
        payload = f"{spec.salt}|{spec.layer_id}|{entity_key}".encode("utf-8")
        digest = hashlib.sha256(payload).digest()
        raw_int = int.from_bytes(digest[:8], byteorder="big", signed=False)
        bucket = raw_int % spec.total_buckets
        return BucketAllocation(
            layer_id=spec.layer_id,
            hash_unit=spec.hash_unit,
            entity_key=entity_key,
            bucket=bucket,
            total_buckets=spec.total_buckets,
            digest_prefix=digest[:6].hex(),
            normalized_unit_value=bucket / float(spec.total_buckets),
        )

    def assign_layers(
        self,
        raw: RawRoomRequest | CleanedRoomRequest | dict[str, Any],
        layer_specs: list[LayerHashSpec],
    ) -> tuple[CleanedRoomRequest, dict[str, BucketAllocation]]:
        cleaned = raw if isinstance(raw, CleanedRoomRequest) else self.clean_request(raw)
        allocations: dict[str, BucketAllocation] = {}
        for spec in layer_specs:
            allocations[spec.layer_id] = self.compute_bucket(cleaned, spec)
        return cleaned, allocations
