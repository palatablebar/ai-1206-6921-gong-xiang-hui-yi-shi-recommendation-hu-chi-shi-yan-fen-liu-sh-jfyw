from __future__ import annotations

import unittest

from cowork_meet_ab.room_req_router.service import RoomReqRouterService
from cowork_meet_ab.shunt_boundary.contracts import (
    MODE_CAMPUS,
    MODE_CAMPUS_TIME_CELL,
    MODE_REQUESTER,
    BoundarySampleInventory,
    ShardingBoundaryConfig,
    allocate_arm_slots,
    extract_batch_key,
    resolve_arm_for_bucket,
    sticky_lookup_keys,
)
from cowork_meet_ab.shunt_boundary.service import ShuntBoundaryService
from cowork_meet_ab.space_mutex_matrix.contracts import ExperimentLayerRule, PriorityTier


def _rank_rule(**overrides) -> ExperimentLayerRule:
    base = dict(
        rule_id="rule_rank_affinity",
        layer_id="layer_room_rank",
        experiment_id="exp_rank_v2",
        tier=PriorityTier.MUTEX_DOMAIN_EXCLUSIVE,
        mutex_domain="room_ranking_core",
        salt="salt_rank_core_v2",
        priority_weight=80,
        bucket_start=0,
        bucket_end=500,
        start_utc="2026-11-01T00:00:00Z",
        end_utc="2026-12-31T23:59:59Z",
        strategy="walk_distance_av_affinity_v2",
        expected_split={"control": 0.5, "treatment": 0.5},
        sharding={"boundary_mode": "campus_time_cell", "contention": True, "time_cell_minutes": 30},
    )
    base.update(overrides)
    return ExperimentLayerRule(**base)


def _cleaned(router: RoomReqRouterService, **overrides):
    payload = {
        "request_id": "req-1",
        "requester_id": "emp_1001",
        "campus_id": "BJ-HQ",
        "slot_start_utc": "2026-12-06T03:00:00Z",
        "attendee_count": 6,
        "duration_minutes": 30,
    }
    payload.update(overrides)
    return router.clean_request(payload)


class TestArmRatioAllocation(unittest.TestCase):
    def test_equal_split_partitions_gate_half_and_half(self) -> None:
        slots = allocate_arm_slots({"control": 0.5, "treatment": 0.5}, 0, 500)
        self.assertEqual([(name, s, e) for name, _r, s, e in slots], [
            ("control", 0, 250), ("treatment", 250, 500),
        ])
        c = resolve_arm_for_bucket(
            experiment_id="e", rule_id="r", layer_id="l",
            expected_split={"control": 0.5, "treatment": 0.5},
            bucket=138, total_buckets=1000, gate_start=0, gate_end=500,
        )
        self.assertEqual(c.arm, "control")
        t = resolve_arm_for_bucket(
            experiment_id="e", rule_id="r", layer_id="l",
            expected_split={"control": 0.5, "treatment": 0.5},
            bucket=415, total_buckets=1000, gate_start=0, gate_end=500,
        )
        self.assertEqual(t.arm, "treatment")
        # Half-open slot boundaries: offset exactly at 250 belongs to treatment.
        edge = resolve_arm_for_bucket(
            experiment_id="e", rule_id="r", layer_id="l",
            expected_split={"control": 0.5, "treatment": 0.5},
            bucket=250, total_buckets=1000, gate_start=0, gate_end=500,
        )
        self.assertEqual(edge.arm, "treatment")

    def test_weighted_split_uses_largest_remainder_and_covers_gate(self) -> None:
        slots = allocate_arm_slots({"control": 0.4, "treatment": 0.6}, 100, 700)
        self.assertEqual(sum(e - s for _n, _r, s, e in slots), 600)
        control = next(s for s in slots if s[0] == "control")
        treatment = next(s for s in slots if s[0] == "treatment")
        self.assertEqual((control[2], control[3]), (100, 340))   # 0.4 * 600 = 240
        self.assertEqual((treatment[2], treatment[3]), (340, 700))  # 360

    def test_thirds_split_never_loses_buckets(self) -> None:
        slots = allocate_arm_slots({"a": 1 / 3, "b": 1 / 3, "c": 1 / 3}, 0, 1000)
        self.assertEqual(sum(e - s for _n, _r, s, e in slots), 1000)
        self.assertEqual(slots[0][2], 0)
        self.assertEqual(slots[-1][3], 1000)
        arms = {name: e - s for name, _r, s, e in slots}
        self.assertEqual(sum(arms.values()), 1000)

    def test_empty_split_falls_back_to_single_control_arm(self) -> None:
        alloc = resolve_arm_for_bucket(
            experiment_id="e", rule_id="r", layer_id="l", expected_split={},
            bucket=123, total_buckets=1000, gate_start=0, gate_end=1000,
        )
        self.assertEqual(alloc.arm, "control")
        self.assertEqual(alloc.ratio, 1.0)

    def test_bucket_outside_gate_raises(self) -> None:
        with self.assertRaises(ValueError):
            resolve_arm_for_bucket(
                experiment_id="e", rule_id="r", layer_id="l",
                expected_split={"control": 1.0}, bucket=600, total_buckets=1000,
                gate_start=0, gate_end=500,
            )

    def test_same_cluster_key_always_gets_same_arm(self) -> None:
        svc = ShuntBoundaryService()
        rule = _rank_rule()
        arms = {svc.resolve_arm(rule, b, 1000).arm for b in (138, 138, 138)}
        self.assertEqual(arms, {"control"})


class TestTimeCellBoundaryKeys(unittest.TestCase):
    def setUp(self) -> None:
        self.router = RoomReqRouterService()
        self.svc = ShuntBoundaryService(self.router)

    def test_thirty_minute_cell_aligns_to_grid(self) -> None:
        cleaned = _cleaned(self.router)
        key_on_hour = self.svc.entity_key_for(cleaned, MODE_CAMPUS_TIME_CELL, 30)
        cleaned_20 = _cleaned(self.router, request_id="req-2", slot_start_utc="2026-12-06T03:20:00Z")
        key_at_20 = self.svc.entity_key_for(cleaned_20, MODE_CAMPUS_TIME_CELL, 30)
        cleaned_40 = _cleaned(self.router, request_id="req-3", slot_start_utc="2026-12-06T03:40:00Z")
        key_at_40 = self.svc.entity_key_for(cleaned_40, MODE_CAMPUS_TIME_CELL, 30)
        self.assertEqual(key_on_hour, "BJ-HQ|2026-12-06T03:00:00Z")
        self.assertEqual(key_at_20, key_on_hour)  # 03:20 floors into the 03:00 cell
        self.assertEqual(key_at_40, "BJ-HQ|2026-12-06T03:30:00Z")

    def test_different_requesters_share_contention_key(self) -> None:
        c1 = _cleaned(self.router, requester_id="emp_1")
        c2 = _cleaned(self.router, requester_id="emp_2", request_id="req-other")
        k1 = self.svc.entity_key_for(c1, MODE_CAMPUS_TIME_CELL, 30)
        k2 = self.svc.entity_key_for(c2, MODE_CAMPUS_TIME_CELL, 30)
        self.assertEqual(k1, k2)
        # Person-level keys would differ and cause cross-arm contamination.
        self.assertNotEqual(
            self.svc.entity_key_for(c1, MODE_REQUESTER, 30),
            self.svc.entity_key_for(c2, MODE_REQUESTER, 30),
        )

    def test_sixty_minute_cell_widens_group(self) -> None:
        c1 = _cleaned(self.router, slot_start_utc="2026-12-06T03:10:00Z")
        c2 = _cleaned(self.router, request_id="r2", slot_start_utc="2026-12-06T03:50:00Z")
        self.assertEqual(
            self.svc.entity_key_for(c1, MODE_CAMPUS_TIME_CELL, 60),
            self.svc.entity_key_for(c2, MODE_CAMPUS_TIME_CELL, 60),
        )


class TestBoundarySelection(unittest.TestCase):
    def setUp(self) -> None:
        self.router = RoomReqRouterService()
        self.svc = ShuntBoundaryService(self.router)
        self.cfg = ShardingBoundaryConfig.from_policy({})

    def test_contention_rank_defaults_to_campus_time_cell(self) -> None:
        cleaned = _cleaned(self.router)
        # Bare rule: contention is inferred from mutex domain/strategy and the
        # resolver chooses the contention cell as the competition/sample balance.
        decision = self.svc.resolve_boundary(rule=_rank_rule(sharding={}), cleaned=cleaned, config=self.cfg)
        self.assertEqual(decision.selected_mode, MODE_CAMPUS_TIME_CELL)
        self.assertTrue(decision.contention_required)
        self.assertTrue(decision.contention_safe)
        self.assertIn("CONTENTION_CELL_BALANCES_COMPETITION_AND_SAMPLES", decision.reason_codes)
        modes = {c.mode for c in decision.candidates}
        self.assertEqual(
            modes,
            {
                "campus_floor_time_cell",
                "campus_room_tier_time_cell",
                "campus_time_cell",
                MODE_CAMPUS,
            },
        )

    def test_mutex_tier_is_contention_by_default_even_without_domain_config(self) -> None:
        rule = ExperimentLayerRule(
            rule_id="rule_custom_mutex", layer_id="layer_custom_rank", experiment_id="exp_custom",
            tier=PriorityTier.MUTEX_DOMAIN_EXCLUSIVE, mutex_domain="custom_pool",
            salt="salt_custom", priority_weight=60, bucket_start=0, bucket_end=1000,
            start_utc="2026-11-01T00:00:00Z", end_utc="2027-01-01T00:00:00Z",
            strategy="generic_ranker", expected_split={"control": 0.5, "treatment": 0.5},
        )
        cfg = ShardingBoundaryConfig.from_policy({"sharding": {"contention_domains": []}})
        decision = self.svc.resolve_boundary(rule=rule, cleaned=_cleaned(self.router), config=cfg)
        self.assertTrue(decision.contention_required)
        self.assertEqual(decision.selected_mode, MODE_CAMPUS_TIME_CELL)

    def test_explicit_rule_boundary_is_honored_with_override_reason(self) -> None:
        cleaned = _cleaned(self.router)
        decision = self.svc.resolve_boundary(rule=_rank_rule(), cleaned=cleaned, config=self.cfg)
        self.assertEqual(decision.selected_mode, MODE_CAMPUS_TIME_CELL)
        self.assertEqual(decision.config_source, "rule_sharding")
        self.assertIn("EXPLICIT_RULE_OVERRIDE", decision.reason_codes)

    def test_person_level_is_not_admissible_in_contention_candidates(self) -> None:
        rule = _rank_rule(sharding={})  # no explicit mode; domain + strategy classify contention
        cfg = ShardingBoundaryConfig.from_policy({"sharding": {"layer_overrides": {}}})
        decision = self.svc.resolve_boundary(rule=rule, cleaned=_cleaned(self.router), config=cfg)
        self.assertEqual(decision.selected_mode, MODE_CAMPUS_TIME_CELL)
        # The contention candidate record only enumerates contention-safe granularities.
        self.assertNotIn(MODE_REQUESTER, {c.mode for c in decision.candidates})

    def test_explicit_person_mode_on_contention_is_flagged_unsafe(self) -> None:
        rule = _rank_rule(
            sharding={"boundary_mode": "requester_id", "contention": True}
        )
        decision = self.svc.resolve_boundary(rule=rule, cleaned=_cleaned(self.router), config=self.cfg)
        self.assertEqual(decision.selected_mode, MODE_REQUESTER)
        self.assertFalse(decision.contention_safe)
        self.assertIn("PERSON_LEVEL_REJECTED_FOR_CONTENTION", decision.reason_codes)

    def test_non_contention_nudge_uses_person_unit(self) -> None:
        rule = ExperimentLayerRule(
            rule_id="rule_nudge", layer_id="layer_checkin_nudge", experiment_id="exp_nudge",
            tier=PriorityTier.ORTHOGONAL_LAYER, mutex_domain="checkin_nudge_ortho",
            salt="salt_nudge", priority_weight=50, bucket_start=100, bucket_end=700,
            start_utc="2026-11-15T00:00:00Z", end_utc="2026-12-25T00:00:00Z",
            strategy="im_checkin_release_10min", expected_split={"control": 0.4, "treatment": 0.6},
        )
        decision = self.svc.resolve_boundary(rule=rule, cleaned=_cleaned(self.router), config=self.cfg)
        self.assertEqual(decision.selected_mode, MODE_REQUESTER)
        self.assertFalse(decision.contention_required)
        self.assertIn("NON_CONTENTION_PERSON_LEVEL_OK", decision.reason_codes)

    def test_sparse_campus_sample_profile_rejects_whole_campus(self) -> None:
        contexts = [
            {"request_id": f"r{i}", "requester_id": f"u{i}", "campus_id": campus,
             "slot_start_utc": f"2026-12-06T0{3 + i % 2}:00:00Z"}
            for i, campus in enumerate(["BJ-HQ", "SH-PUDONG"] * 6)
        ]
        inventory = BoundarySampleInventory.from_contexts(contexts)
        cfg = ShardingBoundaryConfig.from_policy({
            "sharding": {"campus_min_clusters": 4, "min_clusters": 2}
        })
        decision = self.svc.resolve_boundary(
            rule=_rank_rule(), cleaned=_cleaned(self.router), config=cfg, inventory=inventory
        )
        campus_candidate = next(c for c in decision.candidates if c.mode == MODE_CAMPUS)
        self.assertFalse(campus_candidate.sufficient)
        self.assertIn("CAMPUS_MODE_SAMPLE_INADEQUATE", campus_candidate.reason_codes)
        # The resolver does not fall back to whole-campus for a small-traffic experiment.
        self.assertEqual(decision.selected_mode, MODE_CAMPUS_TIME_CELL)

    def test_ledger_inventory_feeds_cluster_counts(self) -> None:
        class _Entry:
            def __init__(self, payload):
                self.payload = payload
                self.experiment_id = payload.get("experiment_id", "exp_rank_v2")

        entries = [
            _Entry({"experiment_id": "exp_rank_v2", "arm": "control",
                    "boundary": {"layer_id": "layer_room_rank", "selected_mode": "campus_time_cell",
                                 "entity_key": f"BJ-HQ|cell-{i}"}})
            for i in range(3)
        ]
        inventory = BoundarySampleInventory.from_ledger_entries(entries)
        self.assertEqual(inventory.cluster_count(MODE_CAMPUS_TIME_CELL), 3)
        decision = self.svc.resolve_boundary(
            rule=_rank_rule(), cleaned=_cleaned(self.router),
            config=ShardingBoundaryConfig.from_policy({"sharding": {"min_clusters": 2}}),
            inventory=inventory,
        )
        cell = next(c for c in decision.candidates if c.mode == MODE_CAMPUS_TIME_CELL)
        self.assertEqual(cell.cluster_count, 3)
        self.assertTrue(cell.sufficient)

    def test_batch_key_extraction_and_lookup_order(self) -> None:
        payload = {"request_id": "r1", "batch_id": "batch-77", "retry_of": "orig-9"}
        self.assertEqual(extract_batch_key(payload), "batch-77")
        keys = sticky_lookup_keys(payload, "r1")
        self.assertEqual(keys[0], "batch:batch-77")
        self.assertIn("request:orig-9", keys)
        self.assertIn("request:r1", keys)
        # No batch markers -> only the request's own key.
        self.assertEqual(sticky_lookup_keys({"request_id": "r2"}, "r2"), ["request:r2"])


if __name__ == "__main__":
    unittest.main()
