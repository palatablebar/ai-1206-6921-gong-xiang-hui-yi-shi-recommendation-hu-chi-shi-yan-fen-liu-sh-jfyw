from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from cowork_meet_ab.meet_exp_registry.contracts import StaleRevisionError
from cowork_meet_ab.room_guard_eval.contracts import GuardEvalInput
from cowork_meet_ab.room_uplift_eval.contracts import CohortConversionInput
from cowork_meet_ab.router_app import RoomRoutingOrchestrator
from cowork_meet_ab.srm_traffic_probe.contracts import ArmTrafficSample


def _build_orchestrator(args: argparse.Namespace) -> RoomRoutingOrchestrator:
    return RoomRoutingOrchestrator.from_config_files(
        db_path=args.db_path,
        policy_path=args.policy_path,
        layers_path=args.layers_path,
    )


def _read_json_arg(path_or_inline: str) -> dict[str, Any]:
    candidate = Path(path_or_inline)
    if candidate.is_file():
        return json.loads(candidate.read_text(encoding="utf-8"))
    return json.loads(path_or_inline)


def _cmd_demo(args: argparse.Namespace) -> int:
    with tempfile.TemporaryDirectory(prefix="cowork_demo_") as tmp_dir:
        db_path = args.db_path if args.db_path != ":temp:" else str(Path(tmp_dir) / "demo.sqlite3")
        orch = RoomRoutingOrchestrator.from_config_files(
            db_path=db_path,
            policy_path=args.policy_path,
            layers_path=args.layers_path,
        )
        summary = orch.run_sample_batch(args.sample_dir)
        snapshot_path = Path(tmp_dir) / "ledger_snapshot.json"
        summary["export_receipt"] = orch.export_ledger_snapshot(snapshot_path)
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


def _cmd_degraded(args: argparse.Namespace) -> int:
    with tempfile.TemporaryDirectory(prefix="cowork_degraded_") as tmp_dir:
        db_path = str(Path(tmp_dir) / "degraded.sqlite3")
        orch = RoomRoutingOrchestrator.from_config_files(
            db_path=db_path,
            policy_path=args.policy_path,
            layers_path=args.layers_path,
        )
        batch_result = orch.run_sample_batch(args.sample_dir)

        active = orch.registry.get_active_revision()
        assert active is not None
        stale_status = "UNEXPECTED_SUCCESS"
        try:
            orch.publish_policy(
                expected_version=0,
                policy=active.policy,
                layers=active.layers,
                actor="stale_worker",
                reason="stale_test",
            )
        except StaleRevisionError as exc:
            stale_status = f"REJECTED_STALE_VERSION(expected={exc.expected_version},active={exc.active_version})"

        extreme_lse = orch.uplift.summarize_logits("extreme_test", [-500.0, 0.0, 500.0])
        report = {
            "isolated_ood_requests": [
                {
                    "request_id": item["request_id"],
                    "guard_reasons": item["guard_eval"]["reason_codes"],
                    "free_energy": item["guard_eval"]["free_energy"],
                }
                for item in batch_result["routed_requests"]
                if item["isolated_to_baseline"]
            ],
            "overlap_issues": batch_result["overlap_issues"],
            "guardrail_trips": [
                {
                    "experiment_id": g["experiment_id"],
                    "action": g["breaker_verdict"]["action"],
                    "reasons": g["breaker_verdict"]["reason_codes"],
                    "invalidated_subsystems": (
                        g["invalidation_broadcast"]["invalidated_subsystems"]
                        if g["invalidation_broadcast"]
                        else []
                    ),
                }
                for g in batch_result["guardrail_reports"]
            ],
            "degenerate_uplift_buckets": [
                {
                    "cohort_id": u["cohort_id"],
                    "status_codes": u["status_codes"],
                    "relative_uplift": u["relative_uplift"],
                }
                for u in batch_result["uplift_reports"]
                if u["degenerate"]
            ],
            "extreme_logits_logsumexp": extreme_lse.to_dict() if extreme_lse else None,
            "stale_revision_guard": stale_status,
            "ledger_chain_valid": batch_result["ledger_verification"]["valid"],
        }
        print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cowork-meet-ab", description="Shared meeting room A/B routing CLI")
    parser.add_argument("--db-path", default=":temp:", help="SQLite WAL vault path")
    parser.add_argument("--policy-path", default="configs/cowork_ab_policy.json")
    parser.add_argument("--layers-path", default="configs/meeting_layers.json")
    parser.add_argument("--sample-dir", default="sample_data")

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("demo", help="Run full sample routing, guardrail, uplift, and ledger export demo")
    sub.add_parser("degraded", help="Run dirty/OOD/SRM/overlap/stale-revision degraded diagnostics")

    p_route = sub.add_parser("route", help="Route a single request JSON payload")
    p_route.add_argument("--input", required=True, help="JSON string or file path")
    p_route.add_argument("--query-time-utc", default=None)

    p_srm = sub.add_parser("srm", help="Run Pearson chi-square SRM and Welford check")
    p_srm.add_argument("--input", required=True, help="JSON string or file path")

    p_uplift = sub.add_parser("uplift", help="Evaluate conversion uplift on cohort JSON")
    p_uplift.add_argument("--input", required=True, help="JSON string or file path")

    p_guard = sub.add_parser("eval-guard", help="Evaluate Helmholtz free-energy OOD guard")
    p_guard.add_argument("--input", required=True, help="JSON string or file path")

    p_pub = sub.add_parser("publish", help="Publish policy revision under optimistic locking")
    p_pub.add_argument("--expected-version", type=int, required=True)
    p_pub.add_argument("--actor", default="cli_admin")
    p_pub.add_argument("--reason", default="cli_publish")

    p_exp = sub.add_parser("export-ledger", help="Atomically export ledger JSON snapshot")
    p_exp.add_argument("--output", required=True)

    p_q = sub.add_parser("assignments", help="Query actual arm assignments from the hash-chain ledger")
    p_q.add_argument("--experiment-id", default=None)
    p_q.add_argument("--arm", default=None)
    p_q.add_argument("--request-id", default=None)
    p_q.add_argument("--batch-key", default=None)
    p_q.add_argument("--version-id", type=int, default=None)
    p_q.add_argument("--config-hash", default=None)
    p_q.add_argument("--layer-id", default=None)
    p_q.add_argument("--limit", type=int, default=500)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "demo":
        return _cmd_demo(args)
    if args.command == "degraded":
        return _cmd_degraded(args)

    if args.db_path == ":temp:":
        args.db_path = "/tmp/cowork_meet_ab_cli.sqlite3"
    orch = _build_orchestrator(args)

    if args.command == "route":
        payload = _read_json_arg(args.input)
        res = orch.route_meeting_request(payload, query_time_utc=args.query_time_utc)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    if args.command == "srm":
        payload = _read_json_arg(args.input)
        arms = [ArmTrafficSample.from_dict(a) for a in payload.get("arms", [])]
        srm = orch.srm_probe.check_srm(str(payload.get("experiment_id", "exp_cli")), arms)
        welford = orch.srm_probe.compare_rates_welford(
            payload.get("control_noshow_series", []),
            payload.get("treatment_noshow_series", []),
        )
        print(json.dumps({"srm_check": srm.to_dict(), "welford_noshow": welford.to_dict()}, indent=2, ensure_ascii=False))
        return 0

    if args.command == "uplift":
        payload = _read_json_arg(args.input)
        res = orch.uplift.evaluate_cohort(CohortConversionInput.from_dict(payload))
        print(json.dumps(res.to_dict(), indent=2, ensure_ascii=False))
        return 0

    if args.command == "eval-guard":
        payload = _read_json_arg(args.input)
        res = orch.guard.evaluate_request(GuardEvalInput.from_dict(payload))
        print(json.dumps(res.to_dict(), indent=2, ensure_ascii=False))
        return 0

    if args.command == "publish":
        policy = json.loads(Path(args.policy_path).read_text(encoding="utf-8"))
        layers_doc = json.loads(Path(args.layers_path).read_text(encoding="utf-8"))
        try:
            res = orch.publish_policy(
                expected_version=args.expected_version,
                policy=policy,
                layers=list(layers_doc.get("layers", [])),
                actor=args.actor,
                reason=args.reason,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
        except StaleRevisionError as exc:
            print(json.dumps({"error": "stale_revision", "expected": exc.expected_version, "active": exc.active_version}), file=sys.stderr)
            return 2

    if args.command == "export-ledger":
        receipt = orch.export_ledger_snapshot(args.output)
        print(json.dumps(receipt, indent=2, ensure_ascii=False))
        return 0

    if args.command == "assignments":
        report = orch.query_assignments(
            experiment_id=args.experiment_id,
            arm=args.arm,
            request_id=args.request_id,
            batch_key=args.batch_key,
            version_id=args.version_id,
            config_hash=args.config_hash,
            layer_id=args.layer_id,
            limit=args.limit,
        )
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
