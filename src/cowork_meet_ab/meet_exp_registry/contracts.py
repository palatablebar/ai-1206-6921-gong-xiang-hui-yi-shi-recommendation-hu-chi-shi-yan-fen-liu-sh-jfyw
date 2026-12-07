from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

BROADCAST_SUBSYSTEMS: tuple[str, ...] = (
    "space_mutex_matrix",
    "noshow_breaker_gate",
    "cowork_ab_ledger",
)


class StaleRevisionError(RuntimeError):
    """Raised when a policy publish or rollback carries an outdated expected_version."""

    def __init__(self, expected_version: int, active_version: int) -> None:
        self.expected_version = expected_version
        self.active_version = active_version
        super().__init__(
            f"stale revision submission: expected_version={expected_version}, active_version={active_version}"
        )


@dataclass(frozen=True)
class RevisionPublishRequest:
    expected_version: int
    policy: dict[str, Any]
    layers: list[dict[str, Any]]
    actor: str = "admin_scheduler"
    reason: str = "policy_update"
    status: str = "ACTIVE"


@dataclass(frozen=True)
class ExperimentRevision:
    version_id: int
    config_hash: str
    policy: dict[str, Any]
    layers: list[dict[str, Any]]
    status: str
    actor: str
    reason: str
    source_version: int | None
    created_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "version_id": self.version_id,
            "config_hash": self.config_hash,
            "policy": self.policy,
            "layers": self.layers,
            "status": self.status,
            "actor": self.actor,
            "reason": self.reason,
            "source_version": self.source_version,
            "created_at_utc": self.created_at_utc,
        }


@dataclass(frozen=True)
class InvalidationBroadcast:
    version_id: int
    previous_config_hash: str
    new_config_hash: str
    invalidated_subsystems: tuple[str, ...] = field(default_factory=tuple)
    cleared_entries_by_subsystem: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version_id": self.version_id,
            "previous_config_hash": self.previous_config_hash,
            "new_config_hash": self.new_config_hash,
            "invalidated_subsystems": list(self.invalidated_subsystems),
            "cleared_entries_by_subsystem": dict(self.cleared_entries_by_subsystem),
        }
