from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from cowork_meet_ab.http_server import create_server
from cowork_meet_ab.router_app import RoomRoutingOrchestrator

PROJECT_ROOT = Path(__file__).resolve().parent.parent
POLICY_PATH = PROJECT_ROOT / "configs" / "cowork_ab_policy.json"
LAYERS_PATH = PROJECT_ROOT / "configs" / "meeting_layers.json"


def _request(request_id: str, requester: str, *, slot: str = "2026-12-06T03:00:00Z",
             campus: str = "BJ-HQ", batch: str | None = None, **extra) -> dict:
    payload = {
        "request_id": request_id,
        "requester_id": requester,
        "campus_id": campus,
        "floor_zone": "T2-14F",
        "attendee_count": 6,
        "duration_minutes": 30,
        "projection_mode": "wireless_cast",
        "slot_start_utc": slot,
    }
    if batch is not None:
        payload["batch_id"] = batch
    payload.update(extra)
    return payload


class TestShuntReceiptAndLedger(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "shunt.sqlite3"
        self.orch = RoomRoutingOrchestrator.from_config_files(
            self.db_path, POLICY_PATH, LAYERS_PATH
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_receipt_is_issued_and_links_to_chain_ledger_entry(self) -> None:
        result = self.orch.route_meeting_request(_request("rcpt-1", "emp_1001", batch="B-RCPT"))
        self.assertFalse(result["isolated_to_baseline"])
        receipt = result["receipt"]
        self.assertTrue(receipt["receipt_id"].startswith("rcpt_v1_"))
        self.assertEqual(receipt["version_id"], 1)
        self.assertEqual(receipt["config_hash"], result["config_hash"])
        self.assertTrue(receipt["version_consistent"])
        self.assertIsNotNone(receipt["ledger_seq_no"])
        self.assertEqual(receipt["ledger_entry_hash"], result["ledger_entry"]["entry_hash"])
        self.assertEqual(receipt["ledger_config_hash"], result["ledger_entry"]["config_hash"])
        self.assertEqual(receipt["receipt_id"], result["ledger_entry"]["payload"]["receipt_id"])
        # Actual arm is a configured ratio arm of the hit experiment.
        self.assertIn(receipt["arm"], {"control", "treatment"})
        self.assertEqual(receipt["experiment_id"], "exp_neural_proximity_v2")
        self.assertEqual(receipt["boundary"]["selected_mode"], "campus_time_cell")
        self.assertEqual(receipt["boundary"]["entity_key"], "BJ-HQ|2026-12-06T03:00:00Z")
        report = self.orch.query_assignments(request_id="rcpt-1")
        self.assertEqual(report["count"], 1)
        self.assertEqual(report["assignments"][0]["arm"], receipt["arm"])
        self.assertTrue(report["chain_valid"])

    def test_same_campus_same_time_cell_different_people_share_arm(self) -> None:
        r1 = self.orch.route_meeting_request(
            _request("group-1", "emp_a", slot="2026-12-06T03:00:00Z", batch="B-G1")
        )
        r2 = self.orch.route_meeting_request(
            _request("group-2", "emp_b", slot="2026-12-06T03:15:00Z", batch="B-G2")
        )
        r3 = self.orch.route_meeting_request(
            _request("group-3", "emp_c", slot="2026-12-06T03:29:00Z", batch="B-G3")
        )
        keys = {r["receipt"]["boundary"]["entity_key"] for r in (r1, r2, r3)}
        buckets = {r["receipt"]["bucket"] for r in (r1, r2, r3)}
        arms = {r["receipt"]["arm"] for r in (r1, r2, r3)}
        self.assertEqual(keys, {"BJ-HQ|2026-12-06T03:00:00Z"})
        self.assertEqual(len(buckets), 1)
        self.assertEqual(len(arms), 1)
        # A different 30-minute cell is an independent competition unit.
        r4 = self.orch.route_meeting_request(
            _request("group-4", "emp_d", slot="2026-12-06T03:30:00Z")
        )
        self.assertEqual(r4["receipt"]["boundary"]["entity_key"], "BJ-HQ|2026-12-06T03:30:00Z")

    def test_arm_proportions_follow_rule_split_across_cells(self) -> None:
        # Distinct allowed-campus x time-cell keys -> deterministic buckets spread over the gate.
        campuses = ["BJ-HQ", "SH-PUDONG", "SZ-NANSHAN", "HZ-XIHU", "CD-GAOXIN"]
        arms = []
        for i in range(240):
            campus = campuses[i % len(campuses)]
            day = 1 + (i // 20) % 28
            hour = 8 + (i // 5) % 10
            minute = (i * 17) % 60
            slot = f"2026-12-{day:02d}T{hour:02d}:{minute:02d}:00Z"
            result = self.orch.route_meeting_request(
                _request(f"ratio-{i}", f"emp_ratio_{i}", slot=slot, campus=campus)
            )
            self.assertFalse(result["isolated_to_baseline"])
            if result["receipt"]["experiment_id"] == "exp_neural_proximity_v2":
                arms.append(result["receipt"]["arm"])
        self.assertGreater(len(arms), 80)
        control_ratio = arms.count("control") / len(arms)
        # 50/50 split with SHA-256 spread; allow statistical tolerance.
        self.assertAlmostEqual(control_ratio, 0.5, delta=0.12)
        self.assertIn("treatment", arms)

    def test_same_batch_retry_keeps_arm_and_reuses_version(self) -> None:
        first = self.orch.route_meeting_request(
            _request("retry-orig", "emp_retry", batch="BOOKING-BATCH-42")
        )
        first_arm = first["receipt"]["arm"]
        first_bucket = first["receipt"]["bucket"]
        first_hash = first["config_hash"]
        first_receipt_id = first["receipt"]["receipt_id"]

        # Retry: new request id, same batch key, slightly different payload shape.
        retry = self.orch.route_meeting_request(
            _request("retry-new-id", "emp_retry", batch="BOOKING-BATCH-42", retry_count=1)
        )
        self.assertTrue(retry["sticky_replay"])
        self.assertTrue(retry["receipt"]["sticky_replay"])
        self.assertEqual(retry["receipt"]["arm"], first_arm)
        self.assertEqual(retry["receipt"]["bucket"], first_bucket)
        self.assertEqual(retry["config_hash"], first_hash)
        self.assertEqual(retry["receipt"]["config_hash"], first_hash)
        self.assertTrue(retry["receipt"]["version_consistent"])
        self.assertEqual(retry["receipt"]["original_receipt_id"], first_receipt_id)
        self.assertNotEqual(retry["receipt"]["receipt_id"], first_receipt_id)
        # Both the original and the retry are queryable in the ledger as actual arms.
        batch_records = self.orch.query_assignments(batch_key="BOOKING-BATCH-42")["assignments"]
        self.assertEqual(len(batch_records), 2)
        self.assertTrue(all(r["arm"] == first_arm for r in batch_records))
        self.assertTrue(any(r["sticky_replay"] for r in batch_records))

    def test_retry_by_stable_request_id_and_retry_of_reference(self) -> None:
        first = self.orch.route_meeting_request(_request("stable-req", "emp_stable"))
        again = self.orch.route_meeting_request(_request("stable-req", "emp_stable"))
        self.assertTrue(again["receipt"]["sticky_replay"])
        self.assertEqual(again["receipt"]["arm"], first["receipt"]["arm"])

        origin = self.orch.route_meeting_request(_request("origin-ref", "emp_ref"))
        referenced = self.orch.route_meeting_request(
            _request("retry-via-ref", "emp_ref", retry_of="origin-ref")
        )
        self.assertTrue(referenced["receipt"]["sticky_replay"])
        self.assertEqual(referenced["receipt"]["arm"], origin["receipt"]["arm"])

    def test_ledger_query_filters_by_experiment_arm_and_version(self) -> None:
        for i in range(6):
            self.orch.route_meeting_request(
                _request(f"q-{i}", f"emp_q_{i}", slot=f"2026-12-06T0{i % 6}:{(i * 11) % 60:02d}:00Z")
            )
        exp_report = self.orch.query_assignments(experiment_id="exp_neural_proximity_v2")
        self.assertGreater(exp_report["count"], 0)
        self.assertTrue(all(a["experiment_id"] == "exp_neural_proximity_v2" for a in exp_report["assignments"]))
        for arm in {"control", "treatment"}:
            arm_report = self.orch.query_assignments(
                experiment_id="exp_neural_proximity_v2", arm=arm
            )
            self.assertTrue(all(a["arm"] == arm for a in arm_report["assignments"]))
        v1 = self.orch.query_assignments(version_id=1)
        self.assertTrue(all(a["version_id"] == 1 for a in v1["assignments"] if a["version_id"] is not None))
        missing = self.orch.query_assignments(version_id=999)
        self.assertEqual(missing["count"], 0)

    def test_release_new_rules_apply_to_new_batch_but_old_batch_replays_v1(self) -> None:
        old = self.orch.route_meeting_request(
            _request("release-old", "emp_old", batch="OLD-BATCH")
        )
        old_arm = old["receipt"]["arm"]
        old_hash = old["config_hash"]

        new_policy = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
        new_policy["sharding"]["time_cell_minutes"] = 60
        new_policy["sharding"]["layer_overrides"]["layer_room_rank"]["time_cell_minutes"] = 60
        new_layers = json.loads(LAYERS_PATH.read_text(encoding="utf-8"))["layers"]
        for layer in new_layers:
            if layer["rule_id"] == "rule_rank_affinity_mutex":
                layer["expected_split"] = {"control": 0.1, "treatment": 0.9}
                layer["sharding"]["time_cell_minutes"] = 60
        published = self.orch.publish_policy(
            expected_version=1, policy=new_policy, layers=new_layers,
            actor="release_engineer", reason="flip_ratio_and_cell",
        )
        self.assertEqual(published["revision"]["version_id"], 2)
        new_hash = published["revision"]["config_hash"]

        new = self.orch.route_meeting_request(
            _request("release-new", "emp_new", slot="2026-12-06T03:00:00Z", batch="NEW-BATCH")
        )
        self.assertEqual(new["version_id"], 2)
        self.assertEqual(new["config_hash"], new_hash)
        self.assertEqual(new["receipt"]["version_id"], 2)
        self.assertEqual(new["receipt"]["arm_ratio"], 0.9)
        self.assertEqual(new["receipt"]["arm"], "treatment")
        self.assertEqual(new["receipt"]["boundary"]["time_cell_minutes"], 60)
        self.assertTrue(new["receipt"]["version_consistent"])

        # Retry of the pre-release batch must keep the v1 arm/version, not the new rules.
        retry_old = self.orch.route_meeting_request(
            _request("release-old-retry", "emp_old", batch="OLD-BATCH")
        )
        self.assertTrue(retry_old["receipt"]["sticky_replay"])
        self.assertEqual(retry_old["version_id"], 1)
        self.assertEqual(retry_old["config_hash"], old_hash)
        self.assertEqual(retry_old["receipt"]["arm"], old_arm)
        self.assertTrue(retry_old["receipt"]["version_consistent"])
        self.assertEqual(retry_old.get("active_version_id"), 2)

        v1_rows = self.orch.query_assignments(version_id=1)["assignments"]
        v2_rows = self.orch.query_assignments(version_id=2)["assignments"]
        self.assertTrue({r["config_hash"] for r in v1_rows} <= {old_hash})
        self.assertTrue(all(r["config_hash"] == new_hash for r in v2_rows))
        self.assertTrue(self.orch.ledger.verify_chain().valid)

    def test_sticky_assignment_survives_orchestrator_restart(self) -> None:
        first = self.orch.route_meeting_request(
            _request("persist-1", "emp_persist", batch="PERSIST-BATCH")
        )
        # Rebuild the orchestrator against the same SQLite vault (process restart).
        restarted = RoomRoutingOrchestrator.from_config_files(
            self.db_path, POLICY_PATH, LAYERS_PATH
        )
        retry = restarted.route_meeting_request(
            _request("persist-2", "emp_persist", batch="PERSIST-BATCH")
        )
        self.assertTrue(retry["receipt"]["sticky_replay"])
        self.assertEqual(retry["receipt"]["arm"], first["receipt"]["arm"])
        self.assertEqual(retry["receipt"]["bucket"], first["receipt"]["bucket"])
        self.assertTrue(restarted.ledger.verify_chain().valid)

    def test_concurrent_routes_keep_chain_and_receipt_ledger_version_pairs(self) -> None:
        errors: list[Exception] = []

        def worker(index: int) -> None:
            try:
                for j in range(30):
                    slot = f"2026-12-06T{8 + (j % 8):02d}:{(j * 7 + index) % 60:02d}:00Z"
                    self.orch.route_meeting_request(
                        _request(
                            f"conc-{index}-{j}", f"emp_conc_{index}_{j}",
                            slot=slot, campus=["BJ-HQ", "SH-PUDONG", "SZ-NANSHAN"][index % 3],
                        )
                    )
            except Exception as exc:  # pragma: no cover - reported via assertion
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertTrue(self.orch.ledger.verify_chain().valid)
        report = self.orch.query_assignments(limit=10000)
        self.assertEqual(report["count"], 8 * 30)
        # Every queried assignment's config hash must correspond to a real ledger row.
        ledger_hashes = {e.config_hash for e in self.orch.ledger.entries()}
        self.assertTrue(all(a["config_hash"] in ledger_hashes for a in report["assignments"]))


class TestShuntHttpApi(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "http-shunt.sqlite3"
        self.orch = RoomRoutingOrchestrator.from_config_files(
            self.db_path, POLICY_PATH, LAYERS_PATH
        )
        self.server = create_server("127.0.0.1", 0, self.orch)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self._tmp.cleanup()

    def _post(self, path: str, body: dict) -> dict:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _get(self, path: str) -> dict:
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def test_wrapped_envelope_merges_outer_batch_key(self) -> None:
        # batch_key sits beside the wrapped request (common gateway envelope).
        body = {"request": _request("envelope-1", "emp_env"), "batch_key": "OUTER-BATCH"}
        routed = self._post("/api/router/receipt", body)
        self.assertEqual(routed["receipt"]["batch_key"], "OUTER-BATCH")
        retry = self._post(
            "/api/router/receipt",
            {"request": _request("envelope-1-retry", "emp_env"), "batch_key": "OUTER-BATCH"},
        )
        self.assertTrue(retry["receipt"]["sticky_replay"])
        self.assertEqual(retry["receipt"]["arm"], routed["receipt"]["arm"])
        query = self._get("/api/ledger/assignments?batch_key=OUTER-BATCH")
        self.assertEqual(query["count"], 2)

    def test_receipt_endpoint_and_assignment_query(self) -> None:
        body = {"request": _request("http-rcpt-1", "emp_http_1", batch="HTTP-BATCH")}
        routed = self._post("/api/router/receipt", body)
        self.assertIn("receipt", routed)
        receipt_id = routed["receipt"]["receipt_id"]
        self.assertEqual(routed["receipt"]["boundary"]["selected_mode"], "campus_time_cell")

        # Retry through the same HTTP entry keeps the arm.
        retry = self._post(
            "/api/router/receipt",
            {"request": _request("http-rcpt-1-retry", "emp_http_1", batch="HTTP-BATCH")},
        )
        self.assertTrue(retry["receipt"]["sticky_replay"])
        self.assertEqual(retry["receipt"]["arm"], routed["receipt"]["arm"])

        query = self._get(
            "/api/ledger/assignments?batch_key=HTTP-BATCH&experiment_id=exp_neural_proximity_v2"
        )
        self.assertEqual(query["count"], 2)
        self.assertTrue(all(a["arm"] == routed["receipt"]["arm"] for a in query["assignments"]))

        receipt_lookup = self._get(f"/api/receipts?receipt_id={receipt_id}")
        self.assertEqual(receipt_lookup["receipt_id"], receipt_id)

        plan = self._post("/api/shunt/plan", {"request": _request("plan-1", "emp_plan")})
        self.assertIn("boundary_decisions", plan)
        self.assertIn("primary_arm", plan)
        self.assertIn(plan["primary_arm"]["arm"], {"control", "treatment"})
        plan_again = self._post("/api/shunt/plan", {"request": _request("plan-1", "emp_plan")})
        self.assertEqual(
            plan_again["primary_arm"]["arm"], plan["primary_arm"]["arm"]
        )
        self.assertEqual(
            plan_again["primary_arm"]["bucket"], plan["primary_arm"]["bucket"]
        )
        # Plan must not write a ledger entry.
        before = len(self.orch.ledger.entries())
        self._post("/api/shunt/plan", {"request": _request("plan-2", "emp_plan_2")})
        self.assertEqual(len(self.orch.ledger.entries()), before)


if __name__ == "__main__":
    unittest.main()
