from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from cowork_meet_ab.cli import main as cli_main
from cowork_meet_ab.http_server import create_server
from cowork_meet_ab.meet_exp_registry.contracts import StaleRevisionError
from cowork_meet_ab.router_app import RoomRoutingOrchestrator

PROJECT_ROOT = Path(__file__).resolve().parent.parent
POLICY_PATH = PROJECT_ROOT / "configs" / "cowork_ab_policy.json"
LAYERS_PATH = PROJECT_ROOT / "configs" / "meeting_layers.json"
SAMPLE_DIR = PROJECT_ROOT / "sample_data"


class TestEndToEndCoworkMeetAB(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "e2e.sqlite3"
        self.orch = RoomRoutingOrchestrator.from_config_files(self.db_path, POLICY_PATH, LAYERS_PATH)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_sample_batch_routes_clean_and_isolates_dirty_requests(self) -> None:
        report = self.orch.run_sample_batch(SAMPLE_DIR)
        self.assertEqual(report["routed_count"], 5)
        self.assertEqual(report["isolated_count"], 3)
        self.assertTrue(report["ledger_verification"]["valid"])
        self.assertEqual(len(report["overlap_issues"]), 1)
        self.assertEqual(report["overlap_issues"][0]["issue_code"], "TIME_WINDOW_OVERLAP")

    def test_breaker_rollback_invalidates_downstream_caches(self) -> None:
        # Warm caches at version 1
        self.orch.route_meeting_request(
            {
                "request_id": "req-warm",
                "requester_id": "emp_10482",
                "campus_id": "BJ-HQ",
                "attendee_count": 6,
                "duration_minutes": 30,
                "projection_mode": "wireless_cast",
                "slot_start_utc": "2026-12-06T03:00:00Z",
            }
        )
        self.assertEqual(self.orch.matrix.cache_stats()["cached_entries"], 1)

        srm_doc = json.loads((SAMPLE_DIR / "srm_noshow_dirty.json").read_text(encoding="utf-8"))
        degraded_batch = srm_doc["telemetry_batches"][1]
        guard_res = self.orch.evaluate_guardrails_and_uplift(degraded_batch, target_rollback_version=1)

        self.assertTrue(guard_res["breaker_verdict"]["should_rollback"])
        self.assertIsNotNone(guard_res["rollback_revision"])
        self.assertIsNotNone(guard_res["invalidation_broadcast"])
        self.assertEqual(
            guard_res["invalidation_broadcast"]["invalidated_subsystems"],
            ["space_mutex_matrix", "noshow_breaker_gate", "cowork_ab_ledger"],
        )
        new_hash = guard_res["rollback_revision"]["config_hash"]
        self.assertEqual(self.orch.matrix.active_config_hash, new_hash)
        self.assertEqual(self.orch.breaker.active_config_hash, new_hash)
        self.assertEqual(self.orch.ledger.active_config_hash, new_hash)
        self.assertEqual(self.orch.matrix.cache_stats()["cached_entries"], 0)

        # Subsequent routing uses the new EMERGENCY_FREEZE rolled-back config
        post = self.orch.route_meeting_request(
            {
                "request_id": "req-post-rollback",
                "requester_id": "emp_10482",
                "campus_id": "BJ-HQ",
                "attendee_count": 6,
                "duration_minutes": 30,
                "projection_mode": "wireless_cast",
                "slot_start_utc": "2026-12-06T03:00:00Z",
            }
        )
        self.assertEqual(post["version_id"], 2)
        self.assertEqual(post["effective_strategy"], "baseline_safe_fallback")

    def test_http_server_routes_health_pipeline_and_conflict(self) -> None:
        server = create_server("127.0.0.1", 0, self.orch)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")
                self.assertEqual(health["active_version"], 1)

            req_body = json.dumps(
                {
                    "request": {
                        "request_id": "http-req-1",
                        "requester_id": "emp_501",
                        "campus_id": "BJ-HQ",
                        "attendee_count": 8,
                        "duration_minutes": 45,
                        "projection_mode": "hdmi",
                        "slot_start_utc": "2026-12-06T04:00:00Z",
                    }
                }
            ).encode("utf-8")
            http_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/pipeline/route",
                data=req_body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(http_req, timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                routed = json.loads(resp.read().decode("utf-8"))
                self.assertFalse(routed["isolated_to_baseline"])

            # Stale publish must return HTTP 409
            stale_body = json.dumps(
                {
                    "expected_version": 0,
                    "policy": json.loads(POLICY_PATH.read_text(encoding="utf-8")),
                    "layers": json.loads(LAYERS_PATH.read_text(encoding="utf-8"))["layers"],
                }
            ).encode("utf-8")
            stale_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/registry/publish",
                data=stale_body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(stale_req, timeout=3)
            self.assertEqual(ctx.exception.code, 409)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_atomic_ledger_export_persists_full_verifiable_chain(self) -> None:
        self.orch.run_sample_batch(SAMPLE_DIR)
        export_path = Path(self._tmp.name) / "exported_ledger.json"
        receipt = self.orch.export_ledger_snapshot(export_path)
        self.assertTrue(receipt["chain_valid"])
        self.assertGreater(receipt["entry_count"], 5)
        doc = json.loads(export_path.read_text(encoding="utf-8"))
        self.assertTrue(doc["chain_verification"]["valid"])

    def test_stale_publish_after_breaker_rollback_raises(self) -> None:
        srm_doc = json.loads((SAMPLE_DIR / "srm_noshow_dirty.json").read_text(encoding="utf-8"))
        self.orch.evaluate_guardrails_and_uplift(srm_doc["telemetry_batches"][1], target_rollback_version=1)
        active = self.orch.registry.get_active_revision()
        assert active is not None
        self.assertEqual(active.version_id, 2)
        with self.assertRaises(StaleRevisionError):
            self.orch.publish_policy(
                expected_version=1,
                policy=active.policy,
                layers=active.layers,
                actor="late_engineer",
            )

    def test_cli_demo_and_degraded_commands_succeed(self) -> None:
        buf_demo = io.StringIO()
        with contextlib.redirect_stdout(buf_demo):
            rc_demo = cli_main(
                [
                    "--policy-path",
                    str(POLICY_PATH),
                    "--layers-path",
                    str(LAYERS_PATH),
                    "--sample-dir",
                    str(SAMPLE_DIR),
                    "demo",
                ]
            )
        buf_deg = io.StringIO()
        with contextlib.redirect_stdout(buf_deg):
            rc_deg = cli_main(
                [
                    "--policy-path",
                    str(POLICY_PATH),
                    "--layers-path",
                    str(LAYERS_PATH),
                    "--sample-dir",
                    str(SAMPLE_DIR),
                    "degraded",
                ]
            )
        self.assertEqual(rc_demo, 0)
        self.assertEqual(rc_deg, 0)
        self.assertTrue(json.loads(buf_demo.getvalue())["ledger_verification"]["valid"])
        self.assertTrue(json.loads(buf_deg.getvalue())["ledger_chain_valid"])


if __name__ == "__main__":
    unittest.main()
