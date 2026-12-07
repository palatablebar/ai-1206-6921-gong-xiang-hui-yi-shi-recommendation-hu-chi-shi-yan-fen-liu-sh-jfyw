from __future__ import annotations

import hashlib
import json
from typing import Any

from cowork_meet_ab.cowork_ab_ledger.service import CoworkAbLedgerService
from cowork_meet_ab.noshow_breaker_gate.service import NoshowBreakerGateService
from cowork_meet_ab.space_mutex_matrix.service import SpaceMutexMatrixService
from cowork_meet_ab.wal_vault import WalOptimisticConflictError, WalVault

from .contracts import (
    BROADCAST_SUBSYSTEMS,
    ExperimentRevision,
    InvalidationBroadcast,
    RevisionPublishRequest,
    StaleRevisionError,
)


def compute_config_hash(policy: dict[str, Any], layers: list[dict[str, Any]], salt_marker: str = "") -> str:
    canonical = json.dumps(
        {
            "policy": policy,
            "layers": layers,
            "salt_marker": salt_marker,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _row_to_revision(row: dict[str, Any]) -> ExperimentRevision:
    return ExperimentRevision(
        version_id=int(row["version_id"]),
        config_hash=str(row["config_hash"]),
        policy=json.loads(str(row["policy_json"])),
        layers=json.loads(str(row["layers_json"])),
        status=str(row["status"]),
        actor=str(row["actor"]),
        reason=str(row["reason"]),
        source_version=int(row["source_version"]) if row.get("source_version") is not None else None,
        created_at_utc=str(row["created_at_utc"]),
    )


class MeetExpRegistryService:
    """Manages versioned experiment policies under SQLite WAL optimistic locking and broadcasts cache invalidations."""

    def __init__(
        self,
        vault: WalVault,
        matrix_service: SpaceMutexMatrixService | None = None,
        breaker_service: NoshowBreakerGateService | None = None,
        ledger_service: CoworkAbLedgerService | None = None,
    ) -> None:
        self.vault = vault
        self.matrix_service = matrix_service or SpaceMutexMatrixService()
        self.breaker_service = breaker_service or NoshowBreakerGateService()
        self.ledger_service = ledger_service or CoworkAbLedgerService()

    def get_active_revision(self) -> ExperimentRevision | None:
        row = self.vault.get_active_revision_row()
        return _row_to_revision(row) if row is not None else None

    def get_revision(self, version_id: int) -> ExperimentRevision | None:
        row = self.vault.get_revision_row(version_id)
        return _row_to_revision(row) if row is not None else None

    def list_revisions(self) -> list[ExperimentRevision]:
        return [_row_to_revision(row) for row in self.vault.list_revision_rows()]

    def _broadcast_invalidation(
        self,
        version_id: int,
        previous_config_hash: str,
        new_config_hash: str,
    ) -> InvalidationBroadcast:
        cleared = {
            "space_mutex_matrix": self.matrix_service.invalidate_for_config_hash(new_config_hash),
            "noshow_breaker_gate": self.breaker_service.invalidate_for_config_hash(new_config_hash),
            "cowork_ab_ledger": self.ledger_service.invalidate_for_config_hash(new_config_hash),
        }
        return InvalidationBroadcast(
            version_id=version_id,
            previous_config_hash=previous_config_hash,
            new_config_hash=new_config_hash,
            invalidated_subsystems=BROADCAST_SUBSYSTEMS,
            cleared_entries_by_subsystem=cleared,
        )

    def publish_revision(
        self,
        req: RevisionPublishRequest,
    ) -> tuple[ExperimentRevision, InvalidationBroadcast]:
        prev = self.get_active_revision()
        prev_hash = prev.config_hash if prev is not None else ""
        config_hash = compute_config_hash(req.policy, req.layers, salt_marker=f"v:{req.expected_version + 1}")
        policy_json = json.dumps(req.policy, sort_keys=True, ensure_ascii=False)
        layers_json = json.dumps(req.layers, sort_keys=True, ensure_ascii=False)

        try:
            row = self.vault.commit_revision_optimistic(
                expected_version=req.expected_version,
                config_hash=config_hash,
                policy_json=policy_json,
                layers_json=layers_json,
                status=req.status,
                actor=req.actor,
                reason=req.reason,
                subsystems=BROADCAST_SUBSYSTEMS,
                source_version=None,
            )
        except WalOptimisticConflictError as exc:
            raise StaleRevisionError(exc.expected_version, exc.actual_version) from exc

        revision = _row_to_revision(row)
        broadcast = self._broadcast_invalidation(revision.version_id, prev_hash, revision.config_hash)
        return revision, broadcast

    def rollback_to_version(
        self,
        expected_version: int,
        target_version: int,
        actor: str = "noshow_breaker",
        reason: str = "automatic_guardrail_rollback",
        freeze_experiment_id: str | None = None,
    ) -> tuple[ExperimentRevision, InvalidationBroadcast]:
        target = self.get_revision(target_version)
        if target is None:
            raise ValueError(f"target_version {target_version} does not exist")
        prev = self.get_active_revision()
        prev_hash = prev.config_hash if prev is not None else ""

        rolled_layers = [dict(layer) for layer in target.layers]
        if freeze_experiment_id:
            rolled_layers.append(
                {
                    "rule_id": f"freeze_{freeze_experiment_id}_v{expected_version + 1}",
                    "layer_id": "layer_room_rank",
                    "experiment_id": freeze_experiment_id,
                    "tier": "EMERGENCY_FREEZE",
                    "mutex_domain": "global_emergency",
                    "salt": "emergency_freeze",
                    "priority_weight": 999,
                    "bucket_start": 0,
                    "bucket_end": 1000,
                    "start_utc": "2026-01-01T00:00:00Z",
                    "end_utc": "2028-01-01T00:00:00Z",
                    "strategy": "baseline_safe_fallback",
                    "expected_split": {"control": 1.0},
                    "enabled": True,
                }
            )

        config_hash = compute_config_hash(
            target.policy,
            rolled_layers,
            salt_marker=f"rollback:{expected_version + 1}:{target_version}",
        )
        policy_json = json.dumps(target.policy, sort_keys=True, ensure_ascii=False)
        layers_json = json.dumps(rolled_layers, sort_keys=True, ensure_ascii=False)

        try:
            row = self.vault.commit_revision_optimistic(
                expected_version=expected_version,
                config_hash=config_hash,
                policy_json=policy_json,
                layers_json=layers_json,
                status="ROLLED_BACK",
                actor=actor,
                reason=reason,
                subsystems=BROADCAST_SUBSYSTEMS,
                source_version=target_version,
            )
        except WalOptimisticConflictError as exc:
            raise StaleRevisionError(exc.expected_version, exc.actual_version) from exc

        revision = _row_to_revision(row)
        broadcast = self._broadcast_invalidation(revision.version_id, prev_hash, revision.config_hash)
        return revision, broadcast
