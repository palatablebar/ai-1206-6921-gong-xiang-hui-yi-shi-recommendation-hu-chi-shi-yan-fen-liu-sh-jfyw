from __future__ import annotations

import unittest

from cowork_meet_ab.noshow_breaker_gate.contracts import (
    BreakerAction,
    BreakerState,
    GuardrailSignal,
    GuardrailThresholds,
)
from cowork_meet_ab.noshow_breaker_gate.service import NoshowBreakerGateService


class TestNoshowBreakerGate(unittest.TestCase):
    def setUp(self) -> None:
        self.thresholds = GuardrailThresholds(
            max_noshow_rate=0.16,
            max_noshow_delta_over_control=0.035,
            max_cancel_rate=0.24,
            max_overtime_occupancy_rate=0.14,
            min_samples_for_trip=80,
            consecutive_watch_limit=2,
            hard_noshow_cap=0.30,
        )
        self.gate = NoshowBreakerGateService(default_thresholds=self.thresholds)

    def test_healthy_signal_keeps_experiment_closed(self) -> None:
        verdict = self.gate.evaluate(
            GuardrailSignal(
                experiment_id="exp_ok",
                layer_id="layer_room_rank",
                sample_count=300,
                treatment_noshow_rate=0.07,
                control_noshow_rate=0.06,
                cancel_rate=0.12,
                overtime_occupancy_rate=0.05,
            ),
            config_hash="h1",
        )
        self.assertEqual(verdict.next_state, BreakerState.CLOSED)
        self.assertEqual(verdict.action, BreakerAction.KEEP_RUNNING)
        self.assertFalse(verdict.should_rollback)

    def test_single_mild_breach_enters_watch_then_trips_on_second(self) -> None:
        mild = GuardrailSignal(
            experiment_id="exp_watch",
            layer_id="layer_room_rank",
            sample_count=120,
            treatment_noshow_rate=0.17,
            control_noshow_rate=0.15,
            cancel_rate=0.15,
            overtime_occupancy_rate=0.08,
        )
        first = self.gate.evaluate(mild, config_hash="h1")
        self.assertEqual(first.next_state, BreakerState.WATCHING)
        self.assertEqual(first.action, BreakerAction.ENTER_WATCH)
        self.assertFalse(first.should_rollback)

        second = self.gate.evaluate(mild, config_hash="h1")
        self.assertEqual(second.next_state, BreakerState.OPEN_ROLLED_BACK)
        self.assertEqual(second.action, BreakerAction.TRIP_ROLLBACK)
        self.assertTrue(second.should_rollback)

    def test_srm_or_hard_noshow_cap_trips_immediately(self) -> None:
        severe = GuardrailSignal(
            experiment_id="exp_severe",
            layer_id="layer_room_rank",
            sample_count=30,
            treatment_noshow_rate=0.32,
            control_noshow_rate=0.05,
            cancel_rate=0.10,
            overtime_occupancy_rate=0.04,
            srm_triggered=True,
        )
        verdict = self.gate.evaluate(severe, config_hash="h1")
        self.assertEqual(verdict.next_state, BreakerState.OPEN_ROLLED_BACK)
        self.assertTrue(verdict.should_rollback)
        self.assertIn("SRM_ALLOCATION_MISMATCH", verdict.reason_codes)
        self.assertIn("HARD_NOSHOW_CAP_BREACHED", verdict.reason_codes)

    def test_low_sample_non_severe_holds_in_watch(self) -> None:
        low_n = GuardrailSignal(
            experiment_id="exp_low_n",
            layer_id="layer_room_rank",
            sample_count=20,
            treatment_noshow_rate=0.20,
            control_noshow_rate=0.08,
            cancel_rate=0.26,
            overtime_occupancy_rate=0.18,
        )
        v1 = self.gate.evaluate(low_n, config_hash="h1")
        v2 = self.gate.evaluate(low_n, config_hash="h1")
        self.assertEqual(v1.next_state, BreakerState.WATCHING)
        self.assertEqual(v2.next_state, BreakerState.WATCHING)
        self.assertIn("INSUFFICIENT_SAMPLES_HOLD_WATCH", v2.reason_codes)

    def test_open_breaker_recovers_via_half_open_probe(self) -> None:
        self.gate.force_state("exp_rec", BreakerState.OPEN_ROLLED_BACK, config_hash="h1", reason="tripped")
        healthy = GuardrailSignal(
            experiment_id="exp_rec",
            layer_id="layer_room_rank",
            sample_count=120,
            treatment_noshow_rate=0.06,
            control_noshow_rate=0.06,
            cancel_rate=0.10,
            overtime_occupancy_rate=0.05,
        )
        probe_step = self.gate.evaluate(healthy, config_hash="h2")
        self.assertEqual(probe_step.next_state, BreakerState.HALF_OPEN_PROBE)
        recovered = self.gate.evaluate(healthy, config_hash="h2")
        self.assertEqual(recovered.next_state, BreakerState.CLOSED)
        self.assertEqual(recovered.action, BreakerAction.RECOVER_TO_CLOSED)

    def test_config_hash_invalidation_clears_cached_thresholds(self) -> None:
        custom = GuardrailThresholds(max_noshow_rate=0.10)
        self.gate.set_thresholds_for_hash("cfg_a", custom)
        self.assertEqual(self.gate.cache_stats()["cached_thresholds"], 1)
        cleared = self.gate.invalidate_for_config_hash("cfg_b")
        self.assertEqual(cleared, 1)
        self.assertEqual(self.gate.active_config_hash, "cfg_b")
        self.assertEqual(self.gate.invalidation_count, 1)


if __name__ == "__main__":
    unittest.main()
