from __future__ import annotations

import math
import unittest

from cowork_meet_ab.srm_traffic_probe.contracts import ArmTrafficSample
from cowork_meet_ab.srm_traffic_probe.service import (
    SrmTrafficProbeService,
    chi_square_p_value,
    welford_online_stats,
)


class TestSrmTrafficProbe(unittest.TestCase):
    def setUp(self) -> None:
        self.probe = SrmTrafficProbeService(default_alpha=0.001, min_total_samples=50)

    def test_balanced_traffic_passes_srm_check(self) -> None:
        arms = [
            ArmTrafficSample(arm_id="control", observed_count=505, expected_ratio=0.5),
            ArmTrafficSample(arm_id="treatment", observed_count=495, expected_ratio=0.5),
        ]
        res = self.probe.check_srm("exp_balanced", arms)
        self.assertFalse(res.srm_detected)
        self.assertEqual(res.status_code, "TRAFFIC_BALANCED")
        self.assertGreater(res.p_value, 0.5)

    def test_skewed_multi_arm_triggers_srm(self) -> None:
        arms = [
            ArmTrafficSample(arm_id="control", observed_count=520, expected_ratio=0.4),
            ArmTrafficSample(arm_id="treat_a", observed_count=310, expected_ratio=0.3),
            ArmTrafficSample(arm_id="treat_b", observed_count=170, expected_ratio=0.3),
        ]
        res = self.probe.check_srm("exp_multi_skew", arms)
        self.assertTrue(res.srm_detected)
        self.assertEqual(res.degrees_of_freedom, 2)
        self.assertEqual(res.status_code, "SRM_DETECTED")
        self.assertLess(res.p_value, 0.001)

    def test_chi_square_p_value_matches_analytic_df2(self) -> None:
        # For df=2, upper tail P(Chi2 >= x) = exp(-x / 2)
        for chi2_val in (0.5, 2.0, 6.0, 14.0):
            expected = math.exp(-chi2_val / 2.0)
            actual = chi_square_p_value(chi2_val, df=2)
            self.assertAlmostEqual(actual, expected, places=9)

    def test_welford_large_offset_and_zero_variance(self) -> None:
        # Large constant offset 1e6 + small perturbation should avoid negative variance
        shifted = [1_000_000.0 + 0.001 * i for i in range(1, 7)]
        stats = welford_online_stats(shifted, metric_name="shifted_noshow")
        self.assertFalse(stats.zero_variance)
        self.assertGreater(stats.sample_variance, 0.0)
        self.assertAlmostEqual(stats.sample_variance, 3.5e-6, places=10)
        self.assertTrue(math.isfinite(stats.std_dev))

        # Constant sequence (zero variance) must not crash or return NaN
        const_ctrl = [0.05] * 10
        const_trt = [0.05] * 10
        comp = self.probe.compare_rates_welford(const_ctrl, const_trt, metric_name="noshow_rate")
        self.assertTrue(comp.control_stats.zero_variance)
        self.assertTrue(comp.treatment_stats.zero_variance)
        self.assertEqual(comp.z_score, 0.0)
        self.assertEqual(comp.status_code, "ZERO_VARIANCE_METRIC")

    def test_empty_traffic_and_insufficient_samples_guards(self) -> None:
        empty = self.probe.check_srm(
            "exp_empty",
            [ArmTrafficSample("control", 0, 0.5), ArmTrafficSample("treatment", 0, 0.5)],
        )
        self.assertEqual(empty.status_code, "EMPTY_TOTAL_TRAFFIC")
        self.assertFalse(empty.srm_detected)

        small = self.probe.check_srm(
            "exp_small",
            [ArmTrafficSample("control", 25, 0.5), ArmTrafficSample("treatment", 5, 0.5)],
        )
        self.assertEqual(small.status_code, "INSUFFICIENT_SAMPLES_FOR_SRM")
        self.assertFalse(small.srm_detected)

    def test_welford_empty_and_significant_drift(self) -> None:
        empty_comp = self.probe.compare_rates_welford([], [0.1, 0.2])
        self.assertEqual(empty_comp.status_code, "EMPTY_ARM_STREAM")
        self.assertEqual(empty_comp.z_score, 0.0)

        ctrl = [0.04, 0.05, 0.045, 0.05, 0.04, 0.045]
        trt = [0.22, 0.24, 0.23, 0.25, 0.24, 0.23]
        sig = self.probe.compare_rates_welford(ctrl, trt)
        self.assertEqual(sig.status_code, "OK")
        self.assertGreater(sig.z_score, 10.0)
        self.assertLess(sig.p_value_two_sided, 1e-6)


if __name__ == "__main__":
    unittest.main()
