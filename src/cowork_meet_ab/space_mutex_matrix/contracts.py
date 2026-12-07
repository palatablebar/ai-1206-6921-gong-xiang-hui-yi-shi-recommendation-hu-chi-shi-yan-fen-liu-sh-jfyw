from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class PriorityTier(str, Enum):
    EMERGENCY_FREEZE = "EMERGENCY_FREEZE"
    MUTEX_DOMAIN_EXCLUSIVE = "MUTEX_DOMAIN_EXCLUSIVE"
    ORTHOGONAL_LAYER = "ORTHOGONAL_LAYER"
    BASELINE_FALLBACK = "BASELINE_FALLBACK"


PRIORITY_TIER_RANK: dict[PriorityTier, int] = {
    PriorityTier.EMERGENCY_FREEZE: 0,
    PriorityTier.MUTEX_DOMAIN_EXCLUSIVE: 1,
    PriorityTier.ORTHOGONAL_LAYER: 2,
    PriorityTier.BASELINE_FALLBACK: 3,
}


@dataclass(frozen=True)
class ExperimentLayerRule:
    rule_id: str
    layer_id: str
    experiment_id: str
    tier: PriorityTier
    mutex_domain: str
    salt: str
    priority_weight: int
    bucket_start: int
    bucket_end: int
    start_utc: str
    end_utc: str
    strategy: str
    expected_split: dict[str, float] = field(default_factory=dict)
    enabled: bool = True
    sharding: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ExperimentLayerRule:
        tier_raw = raw.get("tier", PriorityTier.BASELINE_FALLBACK.value)
        tier = tier_raw if isinstance(tier_raw, PriorityTier) else PriorityTier(str(tier_raw))
        return cls(
            rule_id=str(raw["rule_id"]),
            layer_id=str(raw["layer_id"]),
            experiment_id=str(raw["experiment_id"]),
            tier=tier,
            mutex_domain=str(raw.get("mutex_domain", raw["layer_id"])),
            salt=str(raw.get("salt", "default_salt")),
            priority_weight=int(raw.get("priority_weight", 0)),
            bucket_start=int(raw.get("bucket_start", 0)),
            bucket_end=int(raw.get("bucket_end", 1000)),
            start_utc=str(raw["start_utc"]),
            end_utc=str(raw["end_utc"]),
            strategy=str(raw.get("strategy", "baseline_rank")),
            expected_split={str(k): float(v) for k, v in (raw.get("expected_split") or {}).items()},
            enabled=bool(raw.get("enabled", True)),
            sharding=dict(raw.get("sharding") or {}),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "layer_id": self.layer_id,
            "experiment_id": self.experiment_id,
            "tier": self.tier.value,
            "mutex_domain": self.mutex_domain,
            "salt": self.salt,
            "priority_weight": self.priority_weight,
            "bucket_start": self.bucket_start,
            "bucket_end": self.bucket_end,
            "start_utc": self.start_utc,
            "end_utc": self.end_utc,
            "strategy": self.strategy,
            "expected_split": dict(self.expected_split),
            "enabled": self.enabled,
            "sharding": dict(self.sharding),
        }


@dataclass(frozen=True)
class WindowOverlapIssue:
    layer_id: str
    mutex_domain: str
    rule_a: str
    rule_b: str
    overlap_start_epoch: float
    overlap_end_epoch: float
    bucket_overlap_start: int
    bucket_overlap_end: int
    issue_code: str = "TIME_WINDOW_OVERLAP"

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "mutex_domain": self.mutex_domain,
            "rule_a": self.rule_a,
            "rule_b": self.rule_b,
            "overlap_start_epoch": self.overlap_start_epoch,
            "overlap_end_epoch": self.overlap_end_epoch,
            "bucket_overlap_start": self.bucket_overlap_start,
            "bucket_overlap_end": self.bucket_overlap_end,
            "issue_code": self.issue_code,
        }


@dataclass(frozen=True)
class LayerConflictRecord:
    winning_rule_id: str
    suppressed_rule_id: str
    winning_tier: str
    suppressed_tier: str
    reason_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "winning_rule_id": self.winning_rule_id,
            "suppressed_rule_id": self.suppressed_rule_id,
            "winning_tier": self.winning_tier,
            "suppressed_tier": self.suppressed_tier,
            "reason_code": self.reason_code,
        }


@dataclass(frozen=True)
class ArbitrationDecision:
    config_hash: str
    query_epoch_utc: float
    primary_rule: ExperimentLayerRule | None
    active_orthogonal_rules: tuple[ExperimentLayerRule, ...]
    suppressed_rules: tuple[ExperimentLayerRule, ...]
    conflicts: tuple[LayerConflictRecord, ...]
    overlap_issues: tuple[WindowOverlapIssue, ...]
    effective_strategy: str
    diagnostic_codes: tuple[str, ...]
    cache_hit: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_hash": self.config_hash,
            "query_epoch_utc": self.query_epoch_utc,
            "primary_rule": self.primary_rule.to_dict() if self.primary_rule else None,
            "active_orthogonal_rules": [r.to_dict() for r in self.active_orthogonal_rules],
            "suppressed_rules": [r.to_dict() for r in self.suppressed_rules],
            "conflicts": [c.to_dict() for c in self.conflicts],
            "overlap_issues": [o.to_dict() for o in self.overlap_issues],
            "effective_strategy": self.effective_strategy,
            "diagnostic_codes": list(self.diagnostic_codes),
            "cache_hit": self.cache_hit,
        }
