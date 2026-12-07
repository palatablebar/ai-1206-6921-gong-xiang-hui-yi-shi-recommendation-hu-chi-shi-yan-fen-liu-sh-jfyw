from __future__ import annotations

import argparse
import json
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from cowork_meet_ab.meet_exp_registry.contracts import StaleRevisionError
from cowork_meet_ab.room_guard_eval.contracts import GuardEvalInput
from cowork_meet_ab.room_req_router.contracts import LayerHashSpec
from cowork_meet_ab.room_uplift_eval.contracts import CohortConversionInput
from cowork_meet_ab.router_app import RoomRoutingOrchestrator
from cowork_meet_ab.space_mutex_matrix.contracts import ExperimentLayerRule
from cowork_meet_ab.srm_traffic_probe.contracts import ArmTrafficSample

ROUTE_MANIFEST = [
    {"method": "GET", "path": "/healthz", "description": "Service readiness and active config_hash"},
    {"method": "GET", "path": "/routes", "description": "Available API endpoint manifest"},
    {"method": "GET", "path": "/api/registry/active", "description": "Active experiment policy revision"},
    {"method": "GET", "path": "/api/ledger/entries", "description": "Ledger entries and hash-chain status"},
    {"method": "POST", "path": "/api/router/assign", "description": "Clean meeting request and compute bucket"},
    {"method": "POST", "path": "/api/matrix/arbitrate", "description": "Arbitrate mutex/orthogonal layers"},
    {"method": "POST", "path": "/api/srm/probe", "description": "Chi-square SRM and Welford rate check"},
    {"method": "POST", "path": "/api/breaker/check", "description": "Evaluate no-show circuit breaker"},
    {"method": "POST", "path": "/api/uplift/evaluate", "description": "Calibrated uplift and Wilson intervals"},
    {"method": "POST", "path": "/api/registry/publish", "description": "Publish revision with optimistic lock"},
    {"method": "POST", "path": "/api/registry/rollback", "description": "Rollback revision and invalidate caches"},
    {"method": "POST", "path": "/api/ledger/export", "description": "Atomic os.replace ledger JSON export"},
    {"method": "POST", "path": "/api/guard/evaluate", "description": "Helmholtz free-energy OOD guard"},
    {"method": "POST", "path": "/api/pipeline/route", "description": "End-to-end request routing and ledger append"},
]


class CoworkHttpHandler(BaseHTTPRequestHandler):
    orchestrator: RoomRoutingOrchestrator

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/healthz":
            active = self.orchestrator.registry.get_active_revision()
            verify = self.orchestrator.ledger.verify_chain()
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "active_version": active.version_id if active else 0,
                    "config_hash": active.config_hash if active else "",
                    "ledger_entries": verify.total_entries,
                    "ledger_chain_valid": verify.valid,
                },
            )
            return
        if path == "/routes":
            self._send_json(HTTPStatus.OK, {"routes": ROUTE_MANIFEST})
            return
        if path == "/api/registry/active":
            active = self.orchestrator.registry.get_active_revision()
            if active is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "no_active_revision"})
                return
            self._send_json(
                HTTPStatus.OK,
                {"revision": active.to_dict(), "cache_epochs": self.orchestrator.vault.list_cache_epochs()},
            )
            return
        if path == "/api/ledger/entries":
            verify = self.orchestrator.ledger.verify_chain()
            self._send_json(
                HTTPStatus.OK,
                {
                    "verification": verify.to_dict(),
                    "entries": [e.to_dict() for e in self.orchestrator.ledger.entries()],
                },
            )
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "route_not_found", "path": path})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            body = self._read_json_body()
            if path == "/api/router/assign":
                specs = [
                    LayerHashSpec(
                        layer_id=str(s["layer_id"]),
                        salt=str(s["salt"]),
                        total_buckets=int(s.get("total_buckets", 1000)),
                        hash_unit=str(s.get("hash_unit", "requester_id")),
                    )
                    for s in body.get("layer_specs", [{"layer_id": "layer_room_rank", "salt": "salt_rank_core_v2"}])
                ]
                cleaned, allocations = self.orchestrator.router.assign_layers(body.get("request", body), specs)
                self._send_json(
                    HTTPStatus.OK,
                    {"cleaned_request": cleaned.to_dict(), "allocations": {k: v.to_dict() for k, v in allocations.items()}},
                )
                return

            if path == "/api/matrix/arbitrate":
                active = self.orchestrator.registry.get_active_revision()
                rules = [ExperimentLayerRule.from_dict(r) for r in body.get("layers", active.layers if active else [])]
                decision = self.orchestrator.matrix.arbitrate(
                    rules=rules,
                    buckets_by_layer={str(k): int(v) for k, v in body.get("buckets_by_layer", {}).items()},
                    query_time_utc=str(body["query_time_utc"]),
                    config_hash=str(body.get("config_hash", active.config_hash if active else "default")),
                )
                self._send_json(HTTPStatus.OK, decision.to_dict())
                return

            if path == "/api/srm/probe":
                arms = [ArmTrafficSample.from_dict(a) for a in body.get("arms", [])]
                srm = self.orchestrator.srm_probe.check_srm(str(body.get("experiment_id", "exp_unknown")), arms)
                welford = self.orchestrator.srm_probe.compare_rates_welford(
                    body.get("control_noshow_series", []),
                    body.get("treatment_noshow_series", []),
                    metric_name=str(body.get("metric_name", "noshow_rate")),
                )
                self._send_json(HTTPStatus.OK, {"srm_check": srm.to_dict(), "welford_comparison": welford.to_dict()})
                return

            if path == "/api/breaker/check":
                result = self.orchestrator.evaluate_guardrails_and_uplift(
                    body,
                    target_rollback_version=int(body.get("target_rollback_version", 1)),
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/uplift/evaluate":
                cohort = CohortConversionInput.from_dict(body)
                self._send_json(HTTPStatus.OK, self.orchestrator.uplift.evaluate_cohort(cohort).to_dict())
                return

            if path == "/api/registry/publish":
                result = self.orchestrator.publish_policy(
                    expected_version=int(body["expected_version"]),
                    policy=dict(body["policy"]),
                    layers=list(body["layers"]),
                    actor=str(body.get("actor", "http_api")),
                    reason=str(body.get("reason", "api_publish")),
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/registry/rollback":
                rev, broadcast = self.orchestrator.registry.rollback_to_version(
                    expected_version=int(body["expected_version"]),
                    target_version=int(body.get("target_version", 1)),
                    actor=str(body.get("actor", "http_api")),
                    reason=str(body.get("reason", "manual_rollback")),
                    freeze_experiment_id=body.get("freeze_experiment_id"),
                )
                self._send_json(
                    HTTPStatus.OK,
                    {"revision": rev.to_dict(), "invalidation_broadcast": broadcast.to_dict()},
                )
                return

            if path == "/api/ledger/export":
                target = str(body.get("target_path", os.getenv("COWORK_AB_LEDGER_EXPORT", "/tmp/cowork_ab_ledger.json")))
                self._send_json(HTTPStatus.OK, self.orchestrator.export_ledger_snapshot(target))
                return

            if path == "/api/guard/evaluate":
                guard_res = self.orchestrator.guard.evaluate_request(GuardEvalInput.from_dict(body))
                self._send_json(HTTPStatus.OK, guard_res.to_dict())
                return

            if path == "/api/pipeline/route":
                res = self.orchestrator.route_meeting_request(
                    body.get("request", body),
                    query_time_utc=body.get("query_time_utc"),
                )
                self._send_json(HTTPStatus.OK, res)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "route_not_found", "path": path})
        except StaleRevisionError as exc:
            self._send_json(
                HTTPStatus.CONFLICT,
                {
                    "error": "stale_revision_conflict",
                    "expected_version": exc.expected_version,
                    "active_version": exc.active_version,
                },
            )
        except (KeyError, ValueError, TypeError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "detail": str(exc)})


def create_server(host: str, port: int, orchestrator: RoomRoutingOrchestrator) -> ThreadingHTTPServer:
    class _BoundHandler(CoworkHttpHandler):
        pass

    _BoundHandler.orchestrator = orchestrator
    return ThreadingHTTPServer((host, port), _BoundHandler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Shared meeting room A/B routing HTTP server")
    parser.add_argument("--host", default=os.getenv("COWORK_AB_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("COWORK_AB_PORT", "8000")))
    parser.add_argument("--db-path", default=os.getenv("COWORK_AB_DB_PATH", "/tmp/cowork_meet_ab.sqlite3"))
    parser.add_argument("--policy-path", default=os.getenv("COWORK_AB_POLICY_PATH", "configs/cowork_ab_policy.json"))
    parser.add_argument("--layers-path", default=os.getenv("COWORK_AB_LAYERS_PATH", "configs/meeting_layers.json"))
    args = parser.parse_args(argv)

    orchestrator = RoomRoutingOrchestrator.from_config_files(
        db_path=args.db_path,
        policy_path=args.policy_path,
        layers_path=args.layers_path,
    )
    server = create_server(args.host, args.port, orchestrator)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
