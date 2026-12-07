from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from cowork_meet_ab.cowork_ab_ledger.service import CoworkAbLedgerService
from cowork_meet_ab.meet_exp_registry.contracts import (
    BROADCAST_SUBSYSTEMS,
    RevisionPublishRequest,
    StaleRevisionError,
)
from cowork_meet_ab.meet_exp_registry.service import MeetExpRegistryService
from cowork_meet_ab.noshow_breaker_gate.service import NoshowBreakerGateService
from cowork_meet_ab.space_mutex_matrix.contracts import ExperimentLayerRule, PriorityTier
from cowork_meet_ab.space_mutex_matrix.service import SpaceMutexMatrixService
from cowork_meet_ab.wal_vault import WalVault


class TestMeetExpRegistry(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "registry.sqlite3"
        self.vault = WalVault(self.db_path)
        self.matrix = SpaceMutexMatrixService()
        self.breaker = NoshowBreakerGateService()
        self.ledger = CoworkAbLedgerService()
        self.registry = MeetExpRegistryService(
            vault=self.vault,
            matrix_service=self.matrix,
            breaker_service=self.breaker,
            ledger_service=self.ledger,
        )
        self.base_policy = {"max_noshow_rate": 0.16, "total_buckets": 1000}
        self.base_layers = [
            {
                "rule_id": "rule_v1",
                "layer_id": "layer_room_rank",
                "experiment_id": "exp_v1",
                "tier": "MUTEX_DOMAIN_EXCLUSIVE",
                "mutex_domain": "room_ranking_core",
                "salt": "salt_1",
                "priority_weight": 70,
                "bucket_start": 0,
                "bucket_end": 500,
                "start_utc": "2026-01-01T00:00:00Z",
                "end_utc": "2027-01-01T00:00:00Z",
                "strategy": "rank_v1",
            }
        ]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_initial_publish_creates_monotone_version_and_epochs(self) -> None:
        rev, broadcast = self.registry.publish_revision(
            RevisionPublishRequest(expected_version=0, policy=self.base_policy, layers=self.base_layers)
        )
        self.assertEqual(rev.version_id, 1)
        self.assertEqual(broadcast.invalidated_subsystems, BROADCAST_SUBSYSTEMS)
        epochs = self.vault.list_cache_epochs()
        for subsystem in BROADCAST_SUBSYSTEMS:
            self.assertEqual(epochs[subsystem]["config_hash"], rev.config_hash)

    def test_optimistic_lock_rejects_stale_version(self) -> None:
        rev1, _ = self.registry.publish_revision(
            RevisionPublishRequest(expected_version=0, policy=self.base_policy, layers=self.base_layers)
        )
        rev2, _ = self.registry.publish_revision(
            RevisionPublishRequest(expected_version=rev1.version_id, policy={"max_noshow_rate": 0.12}, layers=self.base_layers)
        )
        self.assertEqual(rev2.version_id, 2)

        with self.assertRaises(StaleRevisionError) as ctx:
            self.registry.publish_revision(
                RevisionPublishRequest(expected_version=1, policy={"max_noshow_rate": 0.99}, layers=self.base_layers)
            )
        self.assertEqual(ctx.exception.expected_version, 1)
        self.assertEqual(ctx.exception.active_version, 2)
        active = self.registry.get_active_revision()
        assert active is not None
        self.assertEqual(active.version_id, 2)
        self.assertEqual(active.policy["max_noshow_rate"], 0.12)

    def test_publish_broadcasts_cache_invalidation_to_three_subsystems(self) -> None:
        rev1, _ = self.registry.publish_revision(
            RevisionPublishRequest(expected_version=0, policy=self.base_policy, layers=self.base_layers)
        )
        rule = ExperimentLayerRule.from_dict(self.base_layers[0])
        self.matrix.arbitrate([rule], {"layer_room_rank": 100}, "2026-12-06T08:00:00Z", config_hash=rev1.config_hash)
        self.ledger.build_summary_view(rev1.config_hash)

        rev2, broadcast = self.registry.publish_revision(
            RevisionPublishRequest(expected_version=1, policy={"max_noshow_rate": 0.14}, layers=self.base_layers)
        )
        self.assertEqual(broadcast.cleared_entries_by_subsystem["space_mutex_matrix"], 1)
        self.assertEqual(broadcast.cleared_entries_by_subsystem["cowork_ab_ledger"], 1)
        self.assertEqual(self.matrix.active_config_hash, rev2.config_hash)
        self.assertEqual(self.breaker.active_config_hash, rev2.config_hash)
        self.assertEqual(self.ledger.active_config_hash, rev2.config_hash)

    def test_rollback_injects_emergency_freeze_and_increments_version(self) -> None:
        self.registry.publish_revision(
            RevisionPublishRequest(expected_version=0, policy=self.base_policy, layers=self.base_layers)
        )
        self.registry.publish_revision(
            RevisionPublishRequest(expected_version=1, policy={"max_noshow_rate": 0.20}, layers=self.base_layers)
        )
        rolled, broadcast = self.registry.rollback_to_version(
            expected_version=2,
            target_version=1,
            freeze_experiment_id="exp_v1",
        )
        self.assertEqual(rolled.version_id, 3)
        self.assertEqual(rolled.status, "ROLLED_BACK")
        self.assertEqual(rolled.source_version, 1)
        self.assertTrue(any(layer["tier"] == PriorityTier.EMERGENCY_FREEZE.value for layer in rolled.layers))
        self.assertEqual(len(broadcast.invalidated_subsystems), 3)

    def test_rollback_rejects_missing_target_or_stale_expected_version(self) -> None:
        self.registry.publish_revision(
            RevisionPublishRequest(expected_version=0, policy=self.base_policy, layers=self.base_layers)
        )
        with self.assertRaises(ValueError):
            self.registry.rollback_to_version(expected_version=1, target_version=99)
        with self.assertRaises(StaleRevisionError):
            self.registry.rollback_to_version(expected_version=0, target_version=1)

    def test_reloaded_vault_preserves_monotone_revision_history(self) -> None:
        self.registry.publish_revision(
            RevisionPublishRequest(expected_version=0, policy=self.base_policy, layers=self.base_layers)
        )
        self.registry.publish_revision(
            RevisionPublishRequest(expected_version=1, policy={"max_noshow_rate": 0.15}, layers=self.base_layers)
        )
        reloaded = MeetExpRegistryService(vault=WalVault(self.db_path))
        history = reloaded.list_revisions()
        self.assertEqual([r.version_id for r in history], [1, 2])
        active = reloaded.get_active_revision()
        assert active is not None
        self.assertEqual(active.version_id, 2)


if __name__ == "__main__":
    unittest.main()
