from __future__ import annotations

import decimal
import math
import unittest

from cowork_meet_ab.room_uplift_eval.contracts import CohortConversionInput
from cowork_meet_ab.room_uplift_eval.service import (
    RoomUpliftEvalService,
    shifted_logsumexp,
    shifted_softmax,
    wilson_confidence_interval,
)


def _decimal_logsumexp_oracle(logits: list[float]) -> float:
    with decimal.localcontext() as ctx:
        ctx.prec = 60
        dec_vals = [decimal.Decimal(str(x)) for x in logits]
        peak = max(dec_vals)
        acc = sum((x - peak).exp() for x in dec_vals)
        return float(peak + acc.ln())


class TestRoomUpliftEval(unittest.TestCase):
    def setUp(self) -> None:
        self.evaluator = RoomUpliftEvalService()

    def test_shifted_logsumexp_matches_decimal_oracle(self) -> None:
        extreme_cases = [
            [-500.0, 0.0, 500.0],
            [-520.0, -505.0, -501.0],
            [498.5, 499.0, 500.0, 497.2],
        ]
        for logits in extreme_cases:
            lse = shifted_logsumexp(logits)
            oracle = _decimal_logsumexp_oracle(logits)
            self.assertTrue(math.isfinite(lse))
            self.assertLess(abs(lse - oracle), 1e-6)

            probs = shifted_softmax(logits)
            self.assertAlmostEqual(sum(probs), 1.0, places=12)
            self.assertTrue(all(math.isfinite(p) and 0.0 <= p <= 1.0 for p in probs))

    def test_empty_and_zero_conversion_guards(self) -> None:
        empty_trt = self.evaluator.evaluate_cohort(
            CohortConversionInput("empty_trt", control_requests=100, control_bookings=30, treatment_requests=0, treatment_bookings=0)
        )
        self.assertTrue(empty_trt.degenerate)
        self.assertIsNone(empty_trt.relative_uplift)
        self.assertIn("EMPTY_TREATMENT_ARM", empty_trt.status_codes)
        self.assertEqual(empty_trt.treatment_ci.upper, 0.0)

        zero_ctrl = self.evaluator.evaluate_cohort(
            CohortConversionInput("zero_ctrl", control_requests=60, control_bookings=0, treatment_requests=60, treatment_bookings=5)
        )
        self.assertTrue(zero_ctrl.degenerate)
        self.assertIsNone(zero_ctrl.relative_uplift)
        self.assertIn("ZERO_CONVERSION_CONTROL", zero_ctrl.status_codes)

    def test_degenerate_both_zero_and_both_full_conversion(self) -> None:
        both_zero = self.evaluator.evaluate_cohort(
            CohortConversionInput("both_zero", 50, 0, 50, 0)
        )
        self.assertEqual(both_zero.z_score, 0.0)
        self.assertEqual(both_zero.p_value_two_sided, 1.0)
        self.assertIn("DEGENERATE_ZERO_VARIANCE", both_zero.status_codes)

        both_full = self.evaluator.evaluate_cohort(
            CohortConversionInput("both_full", 50, 50, 50, 50)
        )
        self.assertEqual(both_full.z_score, 0.0)
        self.assertEqual(both_full.p_value_two_sided, 1.0)
        self.assertIn("DEGENERATE_FULL_CONVERSION", both_full.status_codes)

    def test_normal_uplift_and_wilson_interval_bounds(self) -> None:
        res = self.evaluator.evaluate_cohort(
            CohortConversionInput(
                cohort_id="healthy_cohort",
                control_requests=400,
                control_bookings=120,
                treatment_requests=400,
                treatment_bookings=168,
                control_logits=[3.2, 0.4, -1.0],
                treatment_logits=[4.0, 0.2, -1.2],
            )
        )
        self.assertFalse(res.degenerate)
        self.assertAlmostEqual(res.control_rate, 0.30, places=6)
        self.assertAlmostEqual(res.treatment_rate, 0.42, places=6)
        self.assertAlmostEqual(res.absolute_uplift, 0.12, places=6)
        self.assertAlmostEqual(res.relative_uplift or 0.0, 0.40, places=6)
        self.assertLess(res.p_value_two_sided, 0.001)
        self.assertLess(res.control_ci.lower, res.control_rate)
        self.assertGreater(res.control_ci.upper, res.control_rate)

    def test_wilson_interval_zero_total_returns_zeros(self) -> None:
        ci = wilson_confidence_interval(0, 0)
        self.assertEqual((ci.rate, ci.lower, ci.upper), (0.0, 0.0, 0.0))

    def test_invalid_cohort_bookings_gt_requests_raises(self) -> None:
        with self.assertRaises(ValueError):
            self.evaluator.evaluate_cohort(
                CohortConversionInput("bad_cohort", 10, 15, 10, 5)
            )


if __name__ == "__main__":
    unittest.main()
