from __future__ import annotations

import unittest

from cowork_meet_ab.space_mutex_matrix.contracts import ExperimentLayerRule, PriorityTier
from cowork_meet_ab.space_mutex_matrix.service import SpaceMutexMatrixService, parse_utc_epoch


def _rule(
    rule_id: str,
    layer_id: str,
    tier: PriorityTier,
    mutex_domain: str,
    weight: int,
    b_start: int,
    b_end: int,
    start_utc: str,
    end_utc: str,
    strategy: str,
) -> ExperimentLayerRule:
    return ExperimentLayerRule(
        rule_id=rule_id,
        layer_id=layer_id,
        experiment_id=f"exp_{rule_id}",
        tier=tier,
        mutex_domain=mutex_domain,
        salt="salt_test",
        priority_weight=weight,
        bucket_start=b_start,
        bucket_end=b_end,
        start_utc=start_utc,
        end_utc=end_utc,
        strategy=strategy,
    )


class TestSpaceMutexMatrix(unittest.TestCase):
    def setUp(self) -> None:
        self.matrix = SpaceMutexMatrixService()

    def test_priority_arbitration_invariant_to_rule_order(self) -> None:
        rules = [
            _rule("r_base", "layer_base", PriorityTier.BASELINE_FALLBACK, "base", 90, 0, 1000, "2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z", "baseline"),
            _rule("r_ortho", "layer_nudge", PriorityTier.ORTHOGONAL_LAYER, "nudge", 99, 0, 1000, "2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z", "nudge_v1"),
            _rule("r_mutex", "layer_rank", PriorityTier.MUTEX_DOMAIN_EXCLUSIVE, "rank_core", 50, 0, 1000, "2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z", "neural_rank"),
            _rule("r_freeze", "layer_rank", PriorityTier.EMERGENCY_FREEZE, "emergency", 1, 0, 1000, "2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z", "emergency_baseline"),
        ]
        buckets = {"layer_base": 120, "layer_nudge": 120, "layer_rank": 120}
        forward = self.matrix.arbitrate(rules, buckets, "2026-12-06T08:00:00Z", config_hash="h1")
        reversed_dec = self.matrix.arbitrate(list(reversed(rules)), buckets, "2026-12-06T08:00:00Z", config_hash="h2")

        assert forward.primary_rule is not None and reversed_dec.primary_rule is not None
        self.assertEqual(forward.primary_rule.rule_id, "r_freeze")
        self.assertEqual(reversed_dec.primary_rule.rule_id, "r_freeze")
        self.assertEqual(forward.effective_strategy, reversed_dec.effective_strategy)
        self.assertEqual(len(forward.conflicts), 3)

    def test_mutex_preempts_same_domain_and_composes_orthogonal(self) -> None:
        rules = [
            _rule("r_rank_lo", "layer_rank", PriorityTier.MUTEX_DOMAIN_EXCLUSIVE, "rank_core", 40, 0, 500, "2026-12-01T00:00:00Z", "2026-12-31T00:00:00Z", "rank_lo"),
            _rule("r_rank_hi", "layer_rank", PriorityTier.MUTEX_DOMAIN_EXCLUSIVE, "rank_core", 80, 0, 500, "2026-12-01T00:00:00Z", "2026-12-31T00:00:00Z", "rank_hi"),
            _rule("r_nudge", "layer_nudge", PriorityTier.ORTHOGONAL_LAYER, "nudge", 30, 0, 500, "2026-12-01T00:00:00Z", "2026-12-31T00:00:00Z", "nudge_10m"),
        ]
        dec = self.matrix.arbitrate(rules, {"layer_rank": 200, "layer_nudge": 200}, "2026-12-06T10:00:00Z", config_hash="c1")
        assert dec.primary_rule is not None
        self.assertEqual(dec.primary_rule.rule_id, "r_rank_hi")
        self.assertEqual(dec.effective_strategy, "rank_hi+nudge_10m")
        self.assertEqual([r.rule_id for r in dec.suppressed_rules], ["r_rank_lo"])

    def test_half_open_utc_boundary_and_overlap_scan(self) -> None:
        r_first = _rule("r_first", "layer_rank", PriorityTier.MUTEX_DOMAIN_EXCLUSIVE, "rank_core", 60, 100, 400, "2026-12-06T08:00:00+08:00", "2026-12-06T12:00:00Z", "s1")
        r_adjacent = _rule("r_adj", "layer_rank", PriorityTier.MUTEX_DOMAIN_EXCLUSIVE, "rank_core", 60, 100, 400, "2026-12-06T20:00:00+08:00", "2026-12-07T00:00:00Z", "s2")
        self.assertEqual(parse_utc_epoch("2026-12-06T12:00:00Z"), parse_utc_epoch("2026-12-06T20:00:00+08:00"))
        self.assertEqual(self.matrix.detect_window_overlaps([r_first, r_adjacent]), [])

        # At exact end boundary 12:00Z, r_first must be inactive and r_adjacent must be active
        dec = self.matrix.arbitrate([r_first, r_adjacent], {"layer_rank": 150}, "2026-12-06T12:00:00Z", config_hash="edge")
        assert dec.primary_rule is not None
        self.assertEqual(dec.primary_rule.rule_id, "r_adj")

        # Overlapping time & overlapping bucket span [300, 400)
        r_overlap = _rule("r_ov", "layer_rank", PriorityTier.MUTEX_DOMAIN_EXCLUSIVE, "rank_core", 55, 300, 600, "2026-12-06T10:00:00Z", "2026-12-06T14:00:00Z", "s3")
        overlaps = self.matrix.detect_window_overlaps([r_first, r_overlap])
        self.assertEqual(len(overlaps), 1)
        self.assertEqual(overlaps[0].issue_code, "TIME_WINDOW_OVERLAP")
        self.assertEqual(overlaps[0].bucket_overlap_start, 300)
        self.assertEqual(overlaps[0].bucket_overlap_end, 400)

    def test_bucket_half_open_boundary_exclusion(self) -> None:
        rule = _rule("r_b", "layer_rank", PriorityTier.MUTEX_DOMAIN_EXCLUSIVE, "rank_core", 70, 100, 500, "2026-12-01T00:00:00Z", "2026-12-31T00:00:00Z", "strat_b")
        at_start = self.matrix.arbitrate([rule], {"layer_rank": 100}, "2026-12-06T00:00:00Z", config_hash="b1")
        at_end = self.matrix.arbitrate([rule], {"layer_rank": 500}, "2026-12-06T00:00:00Z", config_hash="b1")
        self.assertIsNotNone(at_start.primary_rule)
        self.assertIsNone(at_end.primary_rule)
        self.assertIn("NO_MATCHING_RULE_DEFAULT_BASELINE", at_end.diagnostic_codes)

    def test_cache_hit_and_config_hash_invalidation(self) -> None:
        rule = _rule("r_c", "layer_rank", PriorityTier.ORTHOGONAL_LAYER, "nudge", 50, 0, 1000, "2026-12-01T00:00:00Z", "2026-12-31T00:00:00Z", "s")
        first = self.matrix.arbitrate([rule], {"layer_rank": 10}, "2026-12-06T00:00:00Z", config_hash="hash_v1")
        second = self.matrix.arbitrate([rule], {"layer_rank": 10}, "2026-12-06T00:00:00Z", config_hash="hash_v1")
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)

        cleared = self.matrix.invalidate_for_config_hash("hash_v2")
        self.assertEqual(cleared, 1)
        third = self.matrix.arbitrate([rule], {"layer_rank": 10}, "2026-12-06T00:00:00Z", config_hash="hash_v2")
        self.assertFalse(third.cache_hit)
        self.assertEqual(self.matrix.invalidation_count, 1)

    def test_invalid_window_raises_value_error(self) -> None:
        bad = _rule("r_bad", "layer_rank", PriorityTier.ORTHOGONAL_LAYER, "d", 10, 0, 500, "2026-12-10T00:00:00Z", "2026-12-01T00:00:00Z", "bad")
        with self.assertRaises(ValueError):
            self.matrix.arbitrate([bad], {"layer_rank": 10}, "2026-12-06T00:00:00Z")


if __name__ == "__main__":
    unittest.main()
