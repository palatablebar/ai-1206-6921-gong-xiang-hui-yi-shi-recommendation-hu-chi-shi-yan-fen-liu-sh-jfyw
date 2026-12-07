from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from cowork_meet_ab.cowork_ab_ledger.contracts import GENESIS_HASH, LedgerEventKind
from cowork_meet_ab.cowork_ab_ledger.service import CoworkAbLedgerService


class TestCoworkAbLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.ledger = CoworkAbLedgerService()

    def test_hash_chain_links_from_genesis_and_verifies(self) -> None:
        e1 = self.ledger.append_record(
            LedgerEventKind.ROUTE_ASSIGNMENT,
            request_id="req-1",
            experiment_id="exp_a",
            bucket_id=42,
            decision="rank_v2",
            config_hash="cfg_1",
            payload={"campus": "BJ-HQ"},
        )
        e2 = self.ledger.append_record(
            LedgerEventKind.BREAKER_ROLLBACK,
            request_id="brk-1",
            experiment_id="exp_a",
            bucket_id=0,
            decision="ROLLBACK_TO_V1",
            config_hash="cfg_2",
            payload={"reason": "NOSHOW_RATE_EXCEEDED"},
        )
        self.assertEqual(e1.prev_hash, GENESIS_HASH)
        self.assertEqual(e2.prev_hash, e1.entry_hash)
        report = self.ledger.verify_chain()
        self.assertTrue(report.valid)
        self.assertEqual(report.total_entries, 2)
        self.assertEqual(report.tail_hash, e2.entry_hash)

    def test_tampered_payload_detected_at_exact_sequence(self) -> None:
        self.ledger.append_record(
            LedgerEventKind.ROUTE_ASSIGNMENT, "r1", "exp_a", 10, "strat_a", "cfg_1", {"slot": 1}
        )
        e2 = self.ledger.append_record(
            LedgerEventKind.ROUTE_ASSIGNMENT, "r2", "exp_a", 20, "strat_b", "cfg_1", {"slot": 2}
        )
        tampered = list(self.ledger.entries())
        tampered[1] = replace(e2, decision="tampered_strat")
        report = self.ledger.verify_chain(tampered)
        self.assertFalse(report.valid)
        self.assertEqual(report.broken_seq, 2)
        self.assertEqual(report.reason, "ENTRY_HASH_TAMPERED")

    def test_sequence_gap_detected(self) -> None:
        e1 = self.ledger.append_record(LedgerEventKind.ROUTE_ASSIGNMENT, "r1", "exp_a", 10, "s", "cfg_1")
        e2 = self.ledger.append_record(LedgerEventKind.ROUTE_ASSIGNMENT, "r2", "exp_a", 20, "s", "cfg_1")
        report = self.ledger.verify_chain([e1, replace(e2, seq_no=4)])
        self.assertFalse(report.valid)
        self.assertEqual(report.broken_seq, 4)

    def test_atomic_snapshot_export_replaces_existing_file_cleanly(self) -> None:
        self.ledger.append_record(LedgerEventKind.POLICY_PUBLISH, "pub-1", "registry", 0, "V1", "cfg_v1")
        with tempfile.TemporaryDirectory() as tmp_dir:
            target = Path(tmp_dir) / "snapshot.json"
            target.write_text('{"old": true}', encoding="utf-8")
            receipt = self.ledger.export_snapshot_atomic(target, config_hash="cfg_v1")
            self.assertTrue(receipt.chain_valid)
            self.assertEqual(receipt.entry_count, 1)
            loaded = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(loaded["config_hash"], "cfg_v1")
            self.assertEqual(len(loaded["entries"]), 1)
            leftovers = [p for p in Path(tmp_dir).iterdir() if ".tmp." in p.name]
            self.assertEqual(leftovers, [])

    def test_unwritable_parent_file_raises_without_corrupting_target(self) -> None:
        self.ledger.append_record(LedgerEventKind.ROUTE_ASSIGNMENT, "r1", "exp_a", 5, "s", "cfg_1")
        with tempfile.TemporaryDirectory() as tmp_dir:
            blocker_file = Path(tmp_dir) / "not_a_directory"
            blocker_file.write_text("blocker", encoding="utf-8")
            with self.assertRaises(OSError):
                self.ledger.export_snapshot_atomic(blocker_file / "snapshot.json", config_hash="cfg_1")

    def test_config_hash_invalidation_clears_summary_cache(self) -> None:
        self.ledger.append_record(LedgerEventKind.ROUTE_ASSIGNMENT, "r1", "exp_a", 5, "s", "cfg_1")
        s1 = self.ledger.build_summary_view("cfg_1")
        self.assertEqual(s1["config_hash"], "cfg_1")
        cleared = self.ledger.invalidate_for_config_hash("cfg_2")
        self.assertEqual(cleared, 1)
        self.assertEqual(self.ledger.active_config_hash, "cfg_2")
        self.assertEqual(self.ledger.invalidation_count, 1)


if __name__ == "__main__":
    unittest.main()
