from __future__ import annotations

import unittest

from cowork_meet_ab.room_guard_eval.contracts import GuardEvalInput, GuardPolicyConfig
from cowork_meet_ab.room_guard_eval.service import (
    RoomGuardEvalService,
    compute_ece,
    helmholtz_free_energy,
    temperature_scaled_softmax,
)


class TestRoomGuardEval(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = GuardPolicyConfig(
            allowed_campuses=("BJ-HQ", "SH-PUDONG", "SZ-NANSHAN"),
            blocked_requester_tiers=("external_bot", "shadow_replay"),
            temperature=1.45,
            free_energy_threshold=-2.35,
        )
        self.guard = RoomGuardEvalService(policy=self.policy)

    def test_in_distribution_request_admitted_with_low_free_energy(self) -> None:
        res = self.guard.evaluate_request(
            GuardEvalInput(
                request_id="req-id-01",
                campus_id="BJ-HQ",
                requester_tier="standard_staff",
                attendee_count=10,
                duration_minutes=60,
                lead_time_hours=12.0,
                requester_noshow_rate=0.04,
                candidate_logits=(6.2, 1.3, -0.4, -1.2),
            )
        )
        self.assertTrue(res.accepted_for_experiment)
        self.assertEqual(res.isolation_action, "ADMIT_TO_EXPERIMENT")
        self.assertLess(res.free_energy, self.policy.free_energy_threshold)
        self.assertIn("IN_DISTRIBUTION_ACCEPTED", res.reason_codes)

    def test_helmholtz_free_energy_and_cross_region_isolation(self) -> None:
        # Flat uncertain logits yield high free energy (> -2.35) and trigger OOD rejection
        ood_logits_req = GuardEvalInput(
            request_id="req-ood-02",
            campus_id="BJ-HQ",
            requester_tier="standard_staff",
            attendee_count=8,
            duration_minutes=45,
            lead_time_hours=4.0,
            requester_noshow_rate=0.03,
            candidate_logits=(0.15, 0.08, -0.02, 0.01),
        )
        ood_res = self.guard.evaluate_request(ood_logits_req)
        self.assertFalse(ood_res.accepted_for_experiment)
        self.assertGreater(ood_res.free_energy, self.policy.free_energy_threshold)
        self.assertIn("HIGH_FREE_ENERGY_OOD", ood_res.reason_codes)

        # Cross-region campus and blocked tier also trigger isolation
        cross_req = GuardEvalInput(
            request_id="req-cross-03",
            campus_id="US-SFO-GUEST",
            requester_tier="external_bot",
            attendee_count=6,
            duration_minutes=30,
            lead_time_hours=1.0,
            requester_noshow_rate=0.05,
            candidate_logits=(6.0, 1.0, -1.0, -1.5),
        )
        cross_res = self.guard.evaluate_request(cross_req)
        self.assertFalse(cross_res.accepted_for_experiment)
        self.assertIn("CROSS_REGION_CAMPUS_ISOLATED", cross_res.reason_codes)
        self.assertIn("TRAFFIC_CONTAMINATION_ISOLATED", cross_res.reason_codes)

    def test_temperature_calibration_reduces_ece_on_overconfident_logits(self) -> None:
        logits_batch = [
            [4.5, 1.2, -0.5],
            [3.8, 2.9, -1.0],
            [2.6, 2.3, -0.8],
            [5.0, 0.5, -1.5],
            [3.2, 2.7, -0.4],
            [2.4, 2.1, -0.3],
        ]
        labels = [0, 1, 1, 0, 1, 0]
        report = self.guard.calibrate_temperature(logits_batch, labels)
        self.assertGreater(report.optimal_temperature, 1.0)
        self.assertLessEqual(report.nll_after, report.nll_before)
        self.assertLess(report.ece_after, report.ece_before)

    def test_helmholtz_free_energy_monotonicity_with_logit_scale(self) -> None:
        weak = helmholtz_free_energy([0.1, 0.0, -0.1], temperature=1.5)
        strong = helmholtz_free_energy([7.0, 1.0, -1.0], temperature=1.5)
        self.assertGreater(weak, strong)

    def test_empty_logits_and_extreme_headcount_rejected(self) -> None:
        res = self.guard.evaluate_request(
            GuardEvalInput(
                request_id="req-empty",
                campus_id="BJ-HQ",
                requester_tier="standard_staff",
                attendee_count=900,
                duration_minutes=30,
                lead_time_hours=1.0,
                requester_noshow_rate=0.92,
                candidate_logits=(),
            )
        )
        self.assertFalse(res.accepted_for_experiment)
        self.assertIn("HEADCOUNT_OOD_ISOLATED", res.reason_codes)
        self.assertIn("EXTREME_NOSHOW_RISK_ISOLATED", res.reason_codes)
        self.assertIn("EMPTY_CANDIDATE_LOGITS_OOD", res.reason_codes)

    def test_ece_perfect_calibration_and_invalid_temperature(self) -> None:
        ece_zero = compute_ece([[0.8, 0.2], [0.8, 0.2], [0.8, 0.2], [0.8, 0.2], [0.2, 0.8]], [0, 0, 0, 0, 0])
        self.assertAlmostEqual(ece_zero, 0.0, places=9)
        with self.assertRaises(ValueError):
            temperature_scaled_softmax([1.0, 2.0], temperature=0.0)


if __name__ == "__main__":
    unittest.main()
