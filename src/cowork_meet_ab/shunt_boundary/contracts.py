"""分流边界、按比例归臂与分流回执契约。

设计目标（对应业务约束）：
1. 同园区同一时段争抢房源的请求必须落在同一归臂单元，避免按人分流造成串组；
2. 边界不能粗到整园区——小流量试验在园区级单元上凑不齐对照，因此默认竞争边界
   取 ``campus_id × 时间格``（竞争组），并依据台账可用样本在候选粒度间选择；
3. 命中实验后按规则 ``expected_split`` 比例在规则桶区间内确定性划分臂；
4. 每次分流出具带版本/配置哈希的回执，实际归臂写入哈希链台账并可查询；
5. 同批重试凭批次键粘性复用首次归臂与首版回执，发版后的新批次按新版本规则归臂。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable

from cowork_meet_ab.room_req_router.contracts import SUPPORTED_HASH_UNITS


# ---- 分流边界粒度（取值同时是 LayerHashSpec.hash_unit） ----
MODE_REQUESTER = "requester_id"
MODE_REQUEST = "request_id"
MODE_CAMPUS_DEPT = "campus_dept"
MODE_CAMPUS = "campus_id"
MODE_CAMPUS_TIME_CELL = "campus_time_cell"
MODE_CAMPUS_FLOOR_TIME_CELL = "campus_floor_time_cell"
MODE_CAMPUS_TIER_TIME_CELL = "campus_room_tier_time_cell"
MODE_BATCH = "batch_key"

#: 按人/按请求粒度：样本最多，但对共享房源竞争实验不安全（会串组）。
PERSON_LEVEL_MODES: frozenset[str] = frozenset({MODE_REQUESTER, MODE_REQUEST})
#: 竞争安全粒度：同一竞争池（园区×时段，可再叠加楼层/房型）整体同臂。
CONTENTION_SAFE_MODES: tuple[str, ...] = (
    MODE_CAMPUS_FLOOR_TIME_CELL,
    MODE_CAMPUS_TIER_TIME_CELL,
    MODE_CAMPUS_TIME_CELL,
    MODE_CAMPUS,
)
#: 从细到粗的候选评估顺序（细粒度单元数更多，更利于小流量凑对照）。
BOUNDARY_HIERARCHY_FINE_TO_COARSE: tuple[str, ...] = (
    MODE_CAMPUS_FLOOR_TIME_CELL,
    MODE_CAMPUS_TIER_TIME_CELL,
    MODE_CAMPUS_TIME_CELL,
    MODE_CAMPUS,
)

DEFAULT_TIME_CELL_MINUTES = 30
DEFAULT_MIN_CLUSTERS = 2
DEFAULT_CAMPUS_MIN_CLUSTERS = 4


class BoundarySelectionReason(str, Enum):
    EXPLICIT_RULE_OVERRIDE = "EXPLICIT_RULE_OVERRIDE"
    EXPLICIT_POLICY_MODE = "EXPLICIT_POLICY_MODE"
    CONTENTION_CELL_BALANCES_COMPETITION_AND_SAMPLES = (
        "CONTENTION_CELL_BALANCES_COMPETITION_AND_SAMPLES"
    )
    NON_CONTENTION_PERSON_LEVEL_OK = "NON_CONTENTION_PERSON_LEVEL_OK"
    PERSON_LEVEL_REJECTED_FOR_CONTENTION = "PERSON_LEVEL_REJECTED_FOR_CONTENTION"
    CAMPUS_MODE_SAMPLE_INADEQUATE = "CAMPUS_MODE_SAMPLE_INADEQUATE"
    FINER_CANDIDATE_MEETS_SAMPLE_THRESHOLD = "FINER_CANDIDATE_MEETS_SAMPLE_THRESHOLD"
    SAMPLE_PROFILE_NOT_PROVIDED = "SAMPLE_PROFILE_NOT_PROVIDED"
    SAMPLE_BELOW_THRESHOLD_DEGRADED = "SAMPLE_BELOW_THRESHOLD_DEGRADED"
    STICKY_BATCH_REPLAY = "STICKY_BATCH_REPLAY"


#: 批次/幂等键在请求体中的候选字段（按优先级）。
BATCH_KEY_FIELDS: tuple[str, ...] = (
    "batch_key",
    "batch_id",
    "retry_batch_id",
    "booking_batch_id",
    "idempotency_key",
    "idempotency-key",
    "booking_id",
    "booking_no",
    "order_id",
    "retry_group_id",
    "assignment_batch",
)
#: 指向原始请求的重试引用字段。
RETRY_REF_FIELDS: tuple[str, ...] = ("retry_of_request_id", "retry_of", "original_request_id")


def extract_batch_key(payload: dict[str, Any]) -> str:
    """Return the canonical same-batch retry key from a request payload, or ``""``."""
    for field_name in BATCH_KEY_FIELDS:
        value = payload.get(field_name)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def extract_retry_refs(payload: dict[str, Any]) -> list[str]:
    refs: list[str] = []
    for field_name in RETRY_REF_FIELDS:
        value = payload.get(field_name)
        if value is not None and str(value).strip():
            refs.append(str(value).strip())
    return refs


def sticky_lookup_keys(payload: dict[str, Any], request_id: str) -> list[str]:
    """Ordered sticky-store keys to consult for a request (batch first, then retry refs, then self)."""
    keys: list[str] = []
    batch = extract_batch_key(payload)
    if batch:
        keys.append(f"batch:{batch}")
    for ref in extract_retry_refs(payload):
        keys.append(f"request:{ref}")
    if request_id:
        keys.append(f"request:{request_id}")
    # de-duplicate while preserving order
    seen: set[str] = set()
    ordered: list[str] = []
    for key in keys:
        if key not in seen:
            seen.add(key)
            ordered.append(key)
    return ordered


def receipt_id_for(version_id: int, config_hash: str, request_id: str, batch_key: str = "") -> str:
    digest = hashlib.sha256(
        f"{version_id}|{config_hash}|{request_id}|{batch_key}".encode("utf-8")
    ).hexdigest()[:16]
    return f"rcpt_v{version_id}_{digest}"


# ---------------------------------------------------------------------------
# 比例归臂
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ArmAllocation:
    """Actual arm resolved for one hit experiment rule."""

    experiment_id: str
    rule_id: str
    layer_id: str
    arm: str
    arm_index: int
    ratio: float
    bucket: int
    total_buckets: int
    gate_start: int
    gate_end: int
    offset: int
    draw_value: float
    arm_slot_start: int
    arm_slot_end: int
    split: dict[str, float] = field(default_factory=dict)
    method: str = "rule_ratio_bucket_partition"

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "rule_id": self.rule_id,
            "layer_id": self.layer_id,
            "arm": self.arm,
            "arm_index": self.arm_index,
            "ratio": self.ratio,
            "bucket": self.bucket,
            "total_buckets": self.total_buckets,
            "gate_start": self.gate_start,
            "gate_end": self.gate_end,
            "offset": self.offset,
            "draw_value": self.draw_value,
            "arm_slot_start": self.arm_slot_start,
            "arm_slot_end": self.arm_slot_end,
            "split": dict(self.split),
            "method": self.method,
        }


def normalize_split(expected_split: dict[str, float] | None) -> list[tuple[str, float]]:
    """Normalize ``{arm: ratio}`` preserving config order; fall back to a single control arm."""
    raw = [(str(k), float(v)) for k, v in (expected_split or {}).items() if v is not None]
    positive = [(name, max(0.0, weight)) for name, weight in raw]
    total = sum(weight for _, weight in positive)
    if not positive or total <= 0.0:
        return [("control", 1.0)]
    return [(name, weight / total) for name, weight in positive]


def allocate_arm_slots(
    split: dict[str, float] | None,
    gate_start: int,
    gate_end: int,
) -> list[tuple[str, float, int, int]]:
    """Partition the rule's bucket gate ``[gate_start, gate_end)`` into contiguous arm slots.

    Uses largest-remainder allocation so every bucket slot is covered and realized arm
    proportions differ from configured ratios by at most one bucket.
    """
    arms = normalize_split(split)
    span = max(0, gate_end - gate_start)
    if span <= 0:
        raise ValueError(f"invalid bucket gate [{gate_start}, {gate_end})")
    exact = [(name, ratio, ratio * span) for name, ratio in arms]
    floors = [(name, ratio, int(value)) for name, ratio, value in exact]
    allocated = sum(count for _, _, count in floors)
    remainder_slots = span - allocated
    # Largest remainder gets the extra slots; ties broken by config order.
    remainders = sorted(
        ((value - int(value), idx) for idx, (_, _, value) in enumerate(exact)),
        key=lambda item: (-item[0], item[1]),
    )
    extra_indexes = {idx for _, idx in remainders[:remainder_slots]}
    slots: list[tuple[str, float, int, int]] = []
    cursor = gate_start
    for idx, (name, ratio, count) in enumerate(floors):
        count += 1 if idx in extra_indexes else 0
        start = cursor
        end = cursor + count
        slots.append((name, ratio, start, end))
        cursor = end
    if cursor != gate_end:
        # Defensive: append any rounding residual to the final arm.
        name, ratio, start, end = slots[-1]
        slots[-1] = (name, ratio, start, gate_end)
    return slots


def resolve_arm_for_bucket(
    *,
    experiment_id: str,
    rule_id: str,
    layer_id: str,
    expected_split: dict[str, float] | None,
    bucket: int,
    total_buckets: int,
    gate_start: int,
    gate_end: int,
) -> ArmAllocation:
    """Map a deterministic layer bucket inside the rule gate to a proportion arm."""
    if not (gate_start <= bucket < gate_end):
        raise ValueError(
            f"bucket {bucket} outside rule gate [{gate_start}, {gate_end}) for {rule_id}"
        )
    slots = allocate_arm_slots(expected_split, gate_start, gate_end)
    offset = bucket - gate_start
    draw_value = offset / float(gate_end - gate_start)
    for arm_index, (arm, ratio, slot_start, slot_end) in enumerate(slots):
        if slot_start <= bucket < slot_end:
            return ArmAllocation(
                experiment_id=experiment_id,
                rule_id=rule_id,
                layer_id=layer_id,
                arm=arm,
                arm_index=arm_index,
                ratio=ratio,
                bucket=bucket,
                total_buckets=total_buckets,
                gate_start=gate_start,
                gate_end=gate_end,
                offset=offset,
                draw_value=draw_value,
                arm_slot_start=slot_start,
                arm_slot_end=slot_end,
                split=dict(normalize_split(expected_split)),
            )
    # Should be unreachable because slots cover the whole gate.
    arm, ratio, slot_start, slot_end = slots[-1]
    return ArmAllocation(
        experiment_id=experiment_id,
        rule_id=rule_id,
        layer_id=layer_id,
        arm=arm,
        arm_index=len(slots) - 1,
        ratio=ratio,
        bucket=bucket,
        total_buckets=total_buckets,
        gate_start=gate_start,
        gate_end=gate_end,
        offset=offset,
        draw_value=draw_value,
        arm_slot_start=slot_start,
        arm_slot_end=slot_end,
        split=dict(normalize_split(expected_split)),
    )


# ---------------------------------------------------------------------------
# 分流边界配置与决策
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ShardingBoundaryConfig:
    """Policy-driven boundary selection parameters (``policy["sharding"]``)."""

    default_mode: str = MODE_REQUESTER
    contention_mode: str = MODE_CAMPUS_TIME_CELL
    time_cell_minutes: int = DEFAULT_TIME_CELL_MINUTES
    contention_domains: tuple[str, ...] = ("room_ranking_core",)
    contention_keywords: tuple[str, ...] = (
        "affinity",
        "capacity_slack",
        "room_rank",
        "recommend",
        "walk_distance",
        "proximity",
    )
    min_clusters: int = DEFAULT_MIN_CLUSTERS
    min_samples_per_arm: int = 1
    campus_min_clusters: int = DEFAULT_CAMPUS_MIN_CLUSTERS
    layer_overrides: dict[str, dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def from_policy(cls, policy: dict[str, Any] | None) -> "ShardingBoundaryConfig":
        raw = dict((policy or {}).get("sharding") or {})
        overrides_raw = raw.get("layer_overrides") or {}
        overrides = {str(k): dict(v or {}) for k, v in dict(overrides_raw).items()}
        domains = tuple(str(x) for x in raw.get("contention_domains", cls.contention_domains))
        keywords = tuple(str(x) for x in raw.get("contention_keywords", cls.contention_keywords))
        return cls(
            default_mode=str(raw.get("default_mode", cls.default_mode)),
            contention_mode=str(raw.get("contention_mode", cls.contention_mode)),
            time_cell_minutes=int(raw.get("time_cell_minutes", DEFAULT_TIME_CELL_MINUTES)),
            contention_domains=domains,
            contention_keywords=keywords,
            min_clusters=int(raw.get("min_clusters", DEFAULT_MIN_CLUSTERS)),
            min_samples_per_arm=int(raw.get("min_samples_per_arm", 1)),
            campus_min_clusters=int(raw.get("campus_min_clusters", DEFAULT_CAMPUS_MIN_CLUSTERS)),
            layer_overrides=overrides,
        )

    def override_for_layer(self, layer_id: str) -> dict[str, Any]:
        return dict(self.layer_overrides.get(layer_id) or {})


@dataclass(frozen=True)
class BoundaryCandidate:
    mode: str
    hash_unit: str
    entity_key: str
    dimensions: tuple[str, ...]
    contention_safe: bool
    cluster_count: int | None = None
    sample_count: int | None = None
    predicted_arm_counts: dict[str, int] = field(default_factory=dict)
    sufficient: bool = True
    reason_codes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "hash_unit": self.hash_unit,
            "entity_key": self.entity_key,
            "dimensions": list(self.dimensions),
            "contention_safe": self.contention_safe,
            "cluster_count": self.cluster_count,
            "sample_count": self.sample_count,
            "predicted_arm_counts": dict(self.predicted_arm_counts),
            "sufficient": self.sufficient,
            "reason_codes": list(self.reason_codes),
        }


@dataclass(frozen=True)
class BoundaryDecision:
    layer_id: str
    rule_id: str
    experiment_id: str
    selected_mode: str
    hash_unit: str
    entity_key: str
    boundary_key: str
    dimensions: tuple[str, ...]
    time_cell_minutes: int
    contention_required: bool
    contention_safe: bool
    reason_codes: tuple[str, ...]
    candidates: tuple[BoundaryCandidate, ...]
    config_source: str = "policy_default"

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "rule_id": self.rule_id,
            "experiment_id": self.experiment_id,
            "selected_mode": self.selected_mode,
            "hash_unit": self.hash_unit,
            "entity_key": self.entity_key,
            "boundary_key": self.boundary_key,
            "dimensions": list(self.dimensions),
            "time_cell_minutes": self.time_cell_minutes,
            "contention_required": self.contention_required,
            "contention_safe": self.contention_safe,
            "reason_codes": list(self.reason_codes),
            "config_source": self.config_source,
            "candidates": [c.to_dict() for c in self.candidates],
        }


@dataclass(frozen=True)
class BoundarySampleInventory:
    """Available-sample evidence for boundary selection.

    ``contexts`` are lightweight request contexts (cleaned requests or dicts with
    campus/floor/tier/slot/requester). When built from the ledger, each recorded
    assignment contributes its persisted boundary entity key / arm.
    """

    contexts: tuple[dict[str, Any], ...] = ()
    observed_keys_by_mode: dict[str, set[str]] = field(default_factory=dict)
    observed_arm_counts: dict[str, dict[str, int]] = field(default_factory=dict)
    source: str = "none"

    @classmethod
    def from_contexts(cls, contexts: Iterable[dict[str, Any]]) -> "BoundarySampleInventory":
        return cls(contexts=tuple(dict(c) for c in contexts), source="request_contexts")

    @classmethod
    def from_ledger_entries(
        cls,
        entries: Iterable[Any],
        experiment_id: str | None = None,
        layer_id: str | None = None,
    ) -> "BoundarySampleInventory":
        keys_by_mode: dict[str, set[str]] = {}
        arm_counts: dict[str, dict[str, int]] = {}
        contexts: list[dict[str, Any]] = []
        for entry in entries:
            payload = getattr(entry, "payload", None) or {}
            exp = getattr(entry, "experiment_id", "") or payload.get("experiment_id", "")
            if experiment_id and exp != experiment_id:
                continue
            boundary = payload.get("boundary") or {}
            mode = boundary.get("selected_mode") or boundary.get("hash_unit")
            entity_key = boundary.get("entity_key")
            entry_layer = boundary.get("layer_id") or payload.get("layer_id")
            if layer_id and entry_layer != layer_id:
                continue
            if mode and entity_key:
                keys_by_mode.setdefault(str(mode), set()).add(str(entity_key))
                arm = payload.get("arm")
                if arm:
                    arm_counts.setdefault(str(mode), {})
                    arm_counts[str(mode)][str(arm)] = arm_counts[str(mode)].get(str(arm), 0) + 1
            cleaned = payload.get("cleaned_request")
            if isinstance(cleaned, dict):
                contexts.append(cleaned)
        return cls(
            contexts=tuple(contexts),
            observed_keys_by_mode={k: set(v) for k, v in keys_by_mode.items()},
            observed_arm_counts={k: dict(v) for k, v in arm_counts.items()},
            source="ledger",
        )

    def cluster_count(self, mode: str) -> int | None:
        if mode in self.observed_keys_by_mode:
            return len(self.observed_keys_by_mode[mode])
        if not self.contexts:
            return None
        # Distinct keys are computed by the resolver with the same key builder;
        # return context count as a conservative upper bound here.
        return len(self.contexts)

    def sample_count(self) -> int:
        return len(self.contexts)


@dataclass(frozen=True)
class AssignmentReceipt:
    """The receipt issued at the recommendation shunting entry for one request."""

    receipt_id: str
    issued_at_utc: str
    request_id: str
    batch_key: str
    sticky_replay: bool
    version_id: int
    config_hash: str
    experiment_id: str
    rule_id: str
    layer_id: str
    arm: str
    arm_index: int
    arm_ratio: float
    bucket: int
    total_buckets: int
    effective_strategy: str
    isolated_to_baseline: bool
    boundary: dict[str, Any]
    arm_assignment: dict[str, Any]
    ledger_seq_no: int | None
    ledger_entry_id: str
    ledger_entry_hash: str
    ledger_config_hash: str
    original_receipt_id: str = ""
    retry_of_ledger_seq: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "receipt_kind": "meeting_room_recommendation_shunt",
            "issued_at_utc": self.issued_at_utc,
            "request_id": self.request_id,
            "batch_key": self.batch_key,
            "sticky_replay": self.sticky_replay,
            "original_receipt_id": self.original_receipt_id,
            "retry_of_ledger_seq": self.retry_of_ledger_seq,
            "version_id": self.version_id,
            "config_hash": self.config_hash,
            "experiment_id": self.experiment_id,
            "rule_id": self.rule_id,
            "layer_id": self.layer_id,
            "arm": self.arm,
            "arm_index": self.arm_index,
            "arm_ratio": self.arm_ratio,
            "bucket": self.bucket,
            "total_buckets": self.total_buckets,
            "effective_strategy": self.effective_strategy,
            "isolated_to_baseline": self.isolated_to_baseline,
            "boundary": dict(self.boundary),
            "arm_assignment": dict(self.arm_assignment),
            "ledger_seq_no": self.ledger_seq_no,
            "ledger_entry_id": self.ledger_entry_id,
            "ledger_entry_hash": self.ledger_entry_hash,
            "ledger_config_hash": self.ledger_config_hash,
            "version_consistent": self.config_hash == self.ledger_config_hash,
        }


# Re-export for convenience and stable import surface.
__all__ = [
    "SUPPORTED_HASH_UNITS",
    "MODE_REQUESTER",
    "MODE_REQUEST",
    "MODE_CAMPUS_DEPT",
    "MODE_CAMPUS",
    "MODE_CAMPUS_TIME_CELL",
    "MODE_CAMPUS_FLOOR_TIME_CELL",
    "MODE_CAMPUS_TIER_TIME_CELL",
    "MODE_BATCH",
    "PERSON_LEVEL_MODES",
    "CONTENTION_SAFE_MODES",
    "BOUNDARY_HIERARCHY_FINE_TO_COARSE",
    "DEFAULT_TIME_CELL_MINUTES",
    "BoundarySelectionReason",
    "BATCH_KEY_FIELDS",
    "RETRY_REF_FIELDS",
    "extract_batch_key",
    "extract_retry_refs",
    "sticky_lookup_keys",
    "receipt_id_for",
    "ArmAllocation",
    "normalize_split",
    "allocate_arm_slots",
    "resolve_arm_for_bucket",
    "ShardingBoundaryConfig",
    "BoundaryCandidate",
    "BoundaryDecision",
    "BoundarySampleInventory",
    "AssignmentReceipt",
]
