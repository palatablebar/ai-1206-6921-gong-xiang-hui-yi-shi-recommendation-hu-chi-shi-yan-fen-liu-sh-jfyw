from __future__ import annotations

import unittest

from cowork_meet_ab.room_req_router.contracts import (
    LayerHashSpec,
    ProjectionMode,
    RawRoomRequest,
    RoomSizeTier,
)
from cowork_meet_ab.room_req_router.service import RoomReqRouterService


class TestRoomReqRouter(unittest.TestCase):
    def setUp(self) -> None:
        self.router = RoomReqRouterService()

    def test_clean_fullwidth_and_chinese_suffix_request(self) -> None:
        raw = RawRoomRequest(
            request_id="req-001",
            requester_id="emp_1001",
            campus_id="bj-hq",
            floor_zone="t2-12f",
            attendee_count="１２人",
            duration_minutes="45分钟",
            projection_mode="无线投屏",
            video_conf_required="是",
            whiteboard_needed="true",
        )
        cleaned = self.router.clean_request(raw)
        self.assertTrue(cleaned.valid)
        self.assertEqual(cleaned.campus_id, "BJ-HQ")
        self.assertEqual(cleaned.floor_zone, "T2-12F")
        self.assertEqual(cleaned.attendee_count, 12)
        self.assertEqual(cleaned.duration_minutes, 45)
        self.assertEqual(cleaned.projection_mode, ProjectionMode.WIRELESS_CAST)
        self.assertEqual(cleaned.room_size_tier, RoomSizeTier.BOARDROOM_M)
        self.assertTrue(cleaned.video_conf_required)
        self.assertTrue(cleaned.whiteboard_needed)

    def test_vc_upgrades_none_projection_and_rounds_duration(self) -> None:
        raw = RawRoomRequest(
            request_id="req-002",
            requester_id="emp_1002",
            campus_id="SH-PUDONG",
            attendee_count=2,
            duration_minutes=23,
            projection_mode="none",
            video_conf_required=True,
        )
        cleaned = self.router.clean_request(raw)
        self.assertTrue(cleaned.valid)
        self.assertEqual(cleaned.projection_mode, ProjectionMode.DUAL_4K_VC)
        self.assertEqual(cleaned.duration_minutes, 30)
        self.assertEqual(cleaned.room_size_tier, RoomSizeTier.FOCUS_POD)
        self.assertIn("PROJECTION_UPGRADED_FOR_VC", cleaned.diagnostic_codes)
        self.assertIn("DURATION_ROUNDED_TO_15M", cleaned.diagnostic_codes)

    def test_rejects_negative_capacity_and_unknown_projection(self) -> None:
        cleaned = self.router.clean_request(
            {
                "request_id": "req-003",
                "requester_id": "emp_1003",
                "campus_id": "SZ-NANSHAN",
                "attendee_count": -5,
                "duration_minutes": 60,
                "projection_mode": "laser_3d",
            }
        )
        self.assertFalse(cleaned.valid)
        self.assertIn("CAPACITY_OUT_OF_RANGE", cleaned.diagnostic_codes)
        self.assertIn("UNSUPPORTED_PROJECTION_MODE", cleaned.diagnostic_codes)

    def test_deterministic_sha256_bucketing_reproducible(self) -> None:
        spec = LayerHashSpec(layer_id="layer_room_rank", salt="salt_rank_v2", total_buckets=1000)
        req = self.router.clean_request(
            {"request_id": "r1", "requester_id": "emp_8842", "campus_id": "BJ-HQ", "attendee_count": 6}
        )
        b1 = self.router.compute_bucket(req, spec)
        b2 = self.router.compute_bucket(req, spec)
        self.assertEqual(b1.bucket, b2.bucket)
        self.assertEqual(b1.digest_prefix, b2.digest_prefix)
        self.assertGreaterEqual(b1.bucket, 0)
        self.assertLess(b1.bucket, 1000)

    def test_orthogonal_salts_decorrelate_layer_assignments(self) -> None:
        spec_a = LayerHashSpec(layer_id="layer_a", salt="salt_alpha_2026", total_buckets=1000)
        spec_b = LayerHashSpec(layer_id="layer_b", salt="salt_beta_2026", total_buckets=1000)
        same_count = 0
        for idx in range(120):
            req = self.router.clean_request(
                {"request_id": f"r-{idx}", "requester_id": f"emp_{idx:04d}", "campus_id": "HZ-XIHU"}
            )
            _, allocs = self.router.assign_layers(req, [spec_a, spec_b])
            if allocs["layer_a"].bucket == allocs["layer_b"].bucket:
                same_count += 1
        self.assertLess(same_count, 5)

    def test_hash_unit_campus_dept_grouping(self) -> None:
        spec = LayerHashSpec(layer_id="layer_dept", salt="salt_dept", total_buckets=500, hash_unit="campus_dept")
        r1 = self.router.clean_request(
            {"request_id": "r1", "requester_id": "u1", "campus_id": "bj-hq", "dept_code": "fin"}
        )
        r2 = self.router.clean_request(
            {"request_id": "r2", "requester_id": "u2", "campus_id": "BJ-HQ", "dept_code": "FIN"}
        )
        self.assertEqual(self.router.compute_bucket(r1, spec).bucket, self.router.compute_bucket(r2, spec).bucket)


if __name__ == "__main__":
    unittest.main()
