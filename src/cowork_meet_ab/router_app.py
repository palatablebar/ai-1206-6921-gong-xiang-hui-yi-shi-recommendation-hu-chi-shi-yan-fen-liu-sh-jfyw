from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cowork_meet_ab.cowork_ab_ledger.contracts import LedgerEntry, LedgerEventKind
from cowork_meet_ab.cowork_ab_ledger.service import CoworkAbLedgerService
from cowork_meet_ab.meet_exp_registry.contracts import RevisionPublishRequest
from cowork_meet_ab.meet_exp_registry.service import MeetExpRegistryService
from cowork_meet_ab.noshow_breaker_gate.contracts import GuardrailSignal, GuardrailThresholds
from cowork_meet_ab.noshow_breaker_gate.service import NoshowBreakerGateService
from cowork_meet_ab.room_guard_eval.contracts import GuardEvalInput, GuardPolicyConfig
from cowork_meet_ab.room_guard_eval.service import RoomGuardEvalService
from cowork_meet_ab.room_req_router.contracts import LayerHashSpec, RawRoomRequest
from cowork_meet_ab.room_req_router.service import RoomReqRouterService
from cowork_meet_ab.room_uplift_eval.contracts import CohortConversionInput
from cowork_meet_ab.room_uplift_eval.service import RoomUpliftEvalService
from cowork_meet_ab.shunt_boundary.contracts import (
    AssignmentReceipt,
    BoundarySampleInventory,
    ShardingBoundaryConfig,
    extract_batch_key,
    receipt_id_for,
    sticky_lookup_keys,
)
from cowork_meet_ab.shunt_boundary.service import ShuntBoundaryService
from cowork_meet_ab.space_mutex_matrix.contracts import ExperimentLayerRule
from cowork_meet_ab.space_mutex_matrix.service import SpaceMutexMatrixService
from cowork_meet_ab.srm_traffic_probe.contracts import ArmTrafficSample
from cowork_meet_ab.srm_traffic_probe.service import SrmTrafficProbeService
from cowork_meet_ab.wal_vault import WalVault


class RoomRoutingOrchestrator:
    """Top-level coordinator composing all eight independent meeting room A/B subsystems."""

    def __init__(
        self,
        db_path: str | Path,
        policy: dict[str, Any] | None = None,
        layers: list[dict[str, Any]] | None = None,
    ) -> None:
        self.vault = WalVault(db_path)
        self.router = RoomReqRouterService()
        self.matrix = SpaceMutexMatrixService()
        self.srm_probe = SrmTrafficProbeService()
        self.breaker = NoshowBreakerGateService()
        self.uplift = RoomUpliftEvalService()
        self.ledger = CoworkAbLedgerService()
        self.registry = MeetExpRegistryService(
            vault=self.vault,
            matrix_service=self.matrix,
            breaker_service=self.breaker,
            ledger_service=self.ledger,
        )
        self.guard = RoomGuardEvalService()
        self.shunt = ShuntBoundaryService(self.router)
        # Serializes the sticky-check -> ledger append -> sticky-claim critical section
        # so concurrent retries/publishes never interleave two versions in one receipt.
        self._commit_lock = threading.RLock()

        stored_rows = self.vault.load_ledger_rows()
        if stored_rows:
            self.ledger.load_entries([LedgerEntry.from_dict(r) for r in stored_rows])

        active = self.registry.get_active_revision()
        if active is None and policy is not None and layers is not None:
            rev, _ = self.registry.publish_revision(
                RevisionPublishRequest(
                    expected_version=0,
                    policy=policy,
                    layers=layers,
                    actor="bootstrap",
                    reason="initial_policy_seed",
                    status="ACTIVE",
                )
            )
            self._sync_policy_settings(rev.policy)
        elif active is not None:
            self._sync_policy_settings(active.policy)
        elif policy is not None:
            self._sync_policy_settings(policy)

    @classmethod
    def from_config_files(
        cls,
        db_path: str | Path,
        policy_path: str | Path,
        layers_path: str | Path,
    ) -> RoomRoutingOrchestrator:
        policy = json.loads(Path(policy_path).read_text(encoding="utf-8"))
        layers_doc = json.loads(Path(layers_path).read_text(encoding="utf-8"))
        layers = list(layers_doc.get("layers", []))
        return cls(db_path=db_path, policy=policy, layers=layers)

    def _sync_policy_settings(self, policy: dict[str, Any]) -> None:
        srm_cfg = policy.get("srm") or {}
        guard_cfg = policy.get("guardrails") or {}
        ood_cfg = policy.get("ood_guard") or {}
        uplift_cfg = policy.get("uplift") or {}

        self.srm_probe = SrmTrafficProbeService(
            default_alpha=float(srm_cfg.get("alpha", 0.001)),
            min_total_samples=int(srm_cfg.get("min_total_samples", 50)),
            variance_eps=float(guard_cfg.get("variance_eps", 1e-12)),
        )
        self.breaker = NoshowBreakerGateService(default_thresholds=GuardrailThresholds.from_dict(guard_cfg))
        self.registry.breaker_service = self.breaker
        self.guard = RoomGuardEvalService(
            policy=GuardPolicyConfig.from_dict(
                ood_cfg,
                allowed_campuses=policy.get("allowed_campuses"),
            )
        )
        self.uplift = RoomUpliftEvalService(
            confidence_z=float(uplift_cfg.get("confidence_z", 1.959963984540054)),
            min_control_rate=float(uplift_cfg.get("min_control_rate_for_relative", 1e-12)),
        )

    def _active_revision_or_raise(self):
        active = self.registry.get_active_revision()
        if active is None:
            raise RuntimeError("no active experiment revision initialized in WalVault")
        return active

    def _guard_for_revision(self, active: Any, raw_payload: dict[str, Any]) -> Any:
        """Build the OOD guard from the pinned revision so a request never evaluates
        with a newer/older policy than the revision it is stamped with."""
        policy = active.policy or {}
        guard = RoomGuardEvalService(
            policy=GuardPolicyConfig.from_dict(
                policy.get("ood_guard") or {},
                allowed_campuses=policy.get("allowed_campuses"),
            )
        )
        return guard

    def _append_and_persist_ledger(
        self,
        event_kind: LedgerEventKind,
        request_id: str,
        experiment_id: str,
        bucket_id: int,
        decision: str,
        config_hash: str,
        payload: dict[str, Any],
    ) -> LedgerEntry:
        with self._commit_lock:
            entry = self.ledger.append_record(
                event_kind=event_kind,
                request_id=request_id,
                experiment_id=experiment_id,
                bucket_id=bucket_id,
                decision=decision,
                config_hash=config_hash,
                payload=payload,
            )
            self.vault.append_ledger_row(entry.to_dict())
            return entry

    # ------------------------------------------------------------------ shunting planning
    def _plan_layer_assignments(
        self,
        active: Any,
        cleaned: Any,
        query_time_utc: str | None,
        inventory: BoundarySampleInventory | None = None,
    ) -> tuple[list[ExperimentLayerRule], int, ShardingBoundaryConfig, dict[str, Any], dict[str, Any]]:
        total_buckets = int((active.policy or {}).get("total_buckets", 1000))
        rules = [ExperimentLayerRule.from_dict(r) for r in active.layers]
        sharding_cfg = ShardingBoundaryConfig.from_policy(active.policy)
        boundary_time = cleaned.slot_start_utc or query_time_utc or ""

        rules_by_layer: dict[str, list[ExperimentLayerRule]] = {}
        for rule in rules:
            rules_by_layer.setdefault(rule.layer_id, []).append(rule)

        boundary_decisions: dict[str, Any] = {}
        specs: list[LayerHashSpec] = []
        for layer_id, layer_rules in rules_by_layer.items():
            decision, spec = self.shunt.plan_layer(
                layer_id=layer_id,
                layer_rules=layer_rules,
                cleaned=cleaned,
                config=sharding_cfg,
                total_buckets=total_buckets,
                inventory=inventory,
                slot_time_utc=boundary_time,
            )
            boundary_decisions[layer_id] = decision
            specs.append(spec)

        _, allocations = self.router.assign_layers(cleaned, specs)
        buckets_by_layer = {layer_id: alloc.bucket for layer_id, alloc in allocations.items()}
        return rules, total_buckets, sharding_cfg, boundary_decisions, {
            "allocations": allocations,
            "buckets_by_layer": buckets_by_layer,
        }

    def preview_shunt_plan(
        self,
        raw_payload: dict[str, Any],
        query_time_utc: str | None = None,
    ) -> dict[str, Any]:
        """Dry-run the boundary + ratio arm plan for the active revision (no ledger write)."""
        active = self._active_revision_or_raise()
        raw_req = RawRoomRequest.from_dict(raw_payload)
        cleaned = self.router.clean_request(raw_req)
        inventory = BoundarySampleInventory.from_ledger_entries(self.ledger.entries())
        rules, total_buckets, _cfg, boundary_decisions, planned = self._plan_layer_assignments(
            active, cleaned, query_time_utc, inventory
        )
        eff_time = query_time_utc or cleaned.slot_start_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        arbitration = self.matrix.arbitrate(
            rules=rules,
            buckets_by_layer=planned["buckets_by_layer"],
            query_time_utc=eff_time,
            config_hash=active.config_hash,
        )
        primary = arbitration.primary_rule
        primary_arm = None
        if primary is not None:
            primary_arm = self.shunt.resolve_arm(
                primary, planned["buckets_by_layer"].get(primary.layer_id, 0), total_buckets
            ).to_dict()
        return {
            "version_id": active.version_id,
            "config_hash": active.config_hash,
            "request_id": cleaned.request_id,
            "cleaned_valid": cleaned.valid,
            "boundary_decisions": {k: v.to_dict() for k, v in boundary_decisions.items()},
            "allocations": {k: v.to_dict() for k, v in planned["allocations"].items()},
            "arbitration": arbitration.to_dict(),
            "primary_arm": primary_arm,
            "batch_key": extract_batch_key(raw_payload),
        }

    # ------------------------------------------------------------------ main entry
    def route_meeting_request(
        self,
        raw_payload: dict[str, Any],
        query_time_utc: str | None = None,
    ) -> dict[str, Any]:
        # Pin the revision for the whole decision: every bucket spec, arm ratio,
        # boundary policy, receipt and ledger row below derives from this snapshot.
        active = self._active_revision_or_raise()
        raw_req = RawRoomRequest.from_dict(raw_payload)
        cleaned = self.router.clean_request(raw_req)

        guard_input = GuardEvalInput(
            request_id=cleaned.request_id,
            campus_id=cleaned.campus_id,
            requester_tier=cleaned.requester_tier,
            attendee_count=cleaned.attendee_count,
            duration_minutes=cleaned.duration_minutes,
            lead_time_hours=cleaned.lead_time_hours,
            requester_noshow_rate=cleaned.requester_noshow_rate,
            candidate_logits=tuple(float(v) for v in raw_payload.get("candidate_logits", (5.8, 1.4, -0.3, -1.0))),
        )
        guard_service = self._guard_for_revision(active, raw_payload)
        guard_result = guard_service.evaluate_request(guard_input)

        inventory = BoundarySampleInventory.from_ledger_entries(self.ledger.entries())
        rules, total_buckets, _sharding_cfg, boundary_decisions, planned = self._plan_layer_assignments(
            active, cleaned, query_time_utc, inventory
        )
        allocations = planned["allocations"]
        buckets_by_layer = planned["buckets_by_layer"]
        batch_key = extract_batch_key(raw_payload)
        lookup_keys = sticky_lookup_keys(raw_payload, cleaned.request_id)

        if not cleaned.valid or not guard_result.accepted_for_experiment:
            return self._route_isolated(
                active=active,
                cleaned=cleaned,
                guard_result=guard_result,
                boundary_decisions=boundary_decisions,
                allocations=allocations,
            )

        eff_time = query_time_utc or cleaned.slot_start_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        arbitration = self.matrix.arbitrate(
            rules=rules,
            buckets_by_layer=buckets_by_layer,
            query_time_utc=eff_time,
            config_hash=active.config_hash,
        )
        primary = arbitration.primary_rule
        exp_id = primary.experiment_id if primary else "exp_baseline_v1"
        primary_bucket = buckets_by_layer.get(primary.layer_id, 0) if primary else 0

        if primary is not None:
            arm = self.shunt.resolve_arm(primary, primary_bucket, total_buckets)
            arm_dict = arm.to_dict()
            arm_name = arm.arm
            arm_index = arm.arm_index
            arm_ratio = arm.ratio
        else:
            arm = None
            arm_dict = {
                "experiment_id": exp_id,
                "rule_id": None,
                "layer_id": None,
                "arm": "baseline",
                "arm_index": -1,
                "ratio": 1.0,
                "bucket": primary_bucket,
                "total_buckets": total_buckets,
                "method": "no_matching_rule_default_baseline",
                "split": {"control": 1.0},
            }
            arm_name = "baseline"
            arm_index = -1
            arm_ratio = 1.0

        orthogonal_arms: dict[str, Any] = {}
        for ortho in arbitration.active_orthogonal_rules:
            if primary is not None and ortho.rule_id == primary.rule_id:
                continue
            ortho_bucket = buckets_by_layer.get(ortho.layer_id)
            if ortho_bucket is None:
                continue
            try:
                orthogonal_arms[ortho.layer_id] = self.shunt.resolve_arm(
                    ortho, ortho_bucket, total_buckets
                ).to_dict()
            except ValueError:
                continue

        primary_boundary = (
            boundary_decisions.get(primary.layer_id)
            if primary is not None
            else next(iter(boundary_decisions.values()), None)
        )
        boundary_dict = primary_boundary.to_dict() if primary_boundary is not None else {}

        # Critical section: same-batch retries must replay the canonical assignment
        # (and its original version), while brand-new batches commit under the pinned
        # active revision. The lock also keeps hash-chain append ordering consistent.
        with self._commit_lock:
            sticky = self.vault.find_sticky_assignment(lookup_keys) if lookup_keys else None
            if sticky is not None:
                return self._build_sticky_replay_response(
                    sticky=sticky,
                    raw_payload=raw_payload,
                    cleaned=cleaned,
                    guard_result=guard_result,
                    active=active,
                    arbitration=arbitration,
                    allocations=allocations,
                    boundary_decisions=boundary_decisions,
                )

            receipt_id = receipt_id_for(active.version_id, active.config_hash, cleaned.request_id, batch_key)
            ledger_payload = {
                "version_id": active.version_id,
                "receipt_id": receipt_id,
                "arm": arm_name,
                "arm_index": arm_index,
                "arm_ratio": arm_ratio,
                "arm_assignment": arm_dict,
                "orthogonal_arms": orthogonal_arms,
                "layer_id": primary.layer_id if primary is not None else None,
                "batch_key": batch_key,
                "sticky_replay": False,
                "boundary": boundary_dict,
                "layer_boundaries": {lid: d.to_dict() for lid, d in boundary_decisions.items()},
                "primary_rule_id": primary.rule_id if primary else None,
                "orthogonal_rule_ids": [r.rule_id for r in arbitration.active_orthogonal_rules],
                "suppressed_rule_ids": [r.rule_id for r in arbitration.suppressed_rules],
                "diagnostics": list(arbitration.diagnostic_codes),
                "cleaned_request": cleaned.to_dict(),
            }
            ledger_entry = self._append_and_persist_ledger(
                event_kind=LedgerEventKind.ROUTE_ASSIGNMENT,
                request_id=cleaned.request_id,
                experiment_id=exp_id,
                bucket_id=primary_bucket,
                decision=arbitration.effective_strategy,
                config_hash=active.config_hash,
                payload=ledger_payload,
            )

            receipt = AssignmentReceipt(
                receipt_id=receipt_id,
                issued_at_utc=ledger_entry.recorded_at_utc,
                request_id=cleaned.request_id,
                batch_key=batch_key,
                sticky_replay=False,
                version_id=active.version_id,
                config_hash=active.config_hash,
                experiment_id=exp_id,
                rule_id=primary.rule_id if primary else "rule_baseline_fallback",
                layer_id=primary.layer_id if primary else "layer_baseline",
                arm=arm_name,
                arm_index=arm_index,
                arm_ratio=arm_ratio,
                bucket=primary_bucket,
                total_buckets=total_buckets,
                effective_strategy=arbitration.effective_strategy,
                isolated_to_baseline=False,
                boundary=boundary_dict,
                arm_assignment=arm_dict,
                ledger_seq_no=ledger_entry.seq_no,
                ledger_entry_id=ledger_entry.entry_id,
                ledger_entry_hash=ledger_entry.entry_hash,
                ledger_config_hash=ledger_entry.config_hash,
            ).to_dict()

            sticky_base = {
                "receipt_id": receipt_id,
                "batch_key": batch_key,
                "request_id": cleaned.request_id,
                "version_id": active.version_id,
                "config_hash": active.config_hash,
                "experiment_id": exp_id,
                "rule_id": primary.rule_id if primary else "rule_baseline_fallback",
                "layer_id": primary.layer_id if primary else "layer_baseline",
                "hash_unit": boundary_dict.get("hash_unit", "requester_id"),
                "entity_key": boundary_dict.get("entity_key", cleaned.requester_id),
                "boundary_mode": boundary_dict.get("selected_mode", "requester_id"),
                "bucket": primary_bucket,
                "arm": arm_name,
                "arm_index": arm_index,
                "arm_ratio": arm_ratio,
                "effective_strategy": arbitration.effective_strategy,
                "receipt_json": receipt,
                "ledger_seq_no": ledger_entry.seq_no,
                "ledger_entry_id": ledger_entry.entry_id,
                "created_at_utc": ledger_entry.recorded_at_utc,
            }
            for key in lookup_keys:
                self.vault.claim_sticky_assignment({**sticky_base, "sticky_key": key})

        return {
            "request_id": cleaned.request_id,
            "version_id": active.version_id,
            "config_hash": active.config_hash,
            "batch_key": batch_key,
            "sticky_replay": False,
            "receipt_id": receipt["receipt_id"],
            "arm": receipt["arm"],
            "receipt": receipt,
            "arm_assignment": arm_dict,
            "boundary": boundary_dict,
            "boundary_decisions": {k: v.to_dict() for k, v in boundary_decisions.items()},
            "cleaned_request": cleaned.to_dict(),
            "guard_eval": guard_result.to_dict(),
            "isolated_to_baseline": False,
            "effective_strategy": arbitration.effective_strategy,
            "arbitration": arbitration.to_dict(),
            "allocations": {k: v.to_dict() for k, v in allocations.items()},
            "ledger_entry": ledger_entry.to_dict(),
        }

    def _route_isolated(
        self,
        *,
        active: Any,
        cleaned: Any,
        guard_result: Any,
        boundary_decisions: dict[str, Any],
        allocations: dict[str, Any],
    ) -> dict[str, Any]:
        primary_boundary = boundary_decisions.get("layer_room_rank") or next(
            iter(boundary_decisions.values()), None
        )
        boundary_dict = primary_boundary.to_dict() if primary_boundary is not None else {}
        receipt_id = receipt_id_for(active.version_id, active.config_hash, cleaned.request_id, "")
        isolated_payload = {
            "version_id": active.version_id,
            "receipt_id": receipt_id,
            "arm": "baseline_isolated",
            "arm_index": -1,
            "arm_ratio": 1.0,
            "layer_id": "exp_baseline_v1",
            "boundary": boundary_dict,
            "layer_boundaries": {lid: d.to_dict() for lid, d in boundary_decisions.items()},
            "cleaned_valid": cleaned.valid,
            "request_diagnostics": list(cleaned.diagnostic_codes),
            "guard_reasons": list(guard_result.reason_codes),
            "free_energy": guard_result.free_energy,
            "cleaned_request": cleaned.to_dict(),
        }
        isolated_entry = self._append_and_persist_ledger(
            event_kind=LedgerEventKind.OOD_ISOLATION,
            request_id=cleaned.request_id,
            experiment_id="exp_baseline_v1",
            bucket_id=-1,
            decision="ISOLATE_TO_BASELINE",
            config_hash=active.config_hash,
            payload=isolated_payload,
        )
        arm_dict = {
            "arm": "baseline_isolated",
            "arm_index": -1,
            "ratio": 1.0,
            "method": "validity_or_ood_guard_isolation",
            "reason_codes": list(guard_result.reason_codes) + list(cleaned.diagnostic_codes),
        }
        receipt = AssignmentReceipt(
            receipt_id=receipt_id,
            issued_at_utc=isolated_entry.recorded_at_utc,
            request_id=cleaned.request_id,
            batch_key="",
            sticky_replay=False,
            version_id=active.version_id,
            config_hash=active.config_hash,
            experiment_id="exp_baseline_v1",
            rule_id="rule_baseline_isolation",
            layer_id="layer_baseline",
            arm="baseline_isolated",
            arm_index=-1,
            arm_ratio=1.0,
            bucket=-1,
            total_buckets=int((active.policy or {}).get("total_buckets", 1000)),
            effective_strategy="baseline_safe_fallback",
            isolated_to_baseline=True,
            boundary=boundary_dict,
            arm_assignment=arm_dict,
            ledger_seq_no=isolated_entry.seq_no,
            ledger_entry_id=isolated_entry.entry_id,
            ledger_entry_hash=isolated_entry.entry_hash,
            ledger_config_hash=isolated_entry.config_hash,
        ).to_dict()
        return {
            "request_id": cleaned.request_id,
            "version_id": active.version_id,
            "config_hash": active.config_hash,
            "batch_key": "",
            "sticky_replay": False,
            "receipt_id": receipt["receipt_id"],
            "arm": receipt["arm"],
            "receipt": receipt,
            "arm_assignment": arm_dict,
            "boundary": boundary_dict,
            "boundary_decisions": {k: v.to_dict() for k, v in boundary_decisions.items()},
            "cleaned_request": cleaned.to_dict(),
            "guard_eval": guard_result.to_dict(),
            "isolated_to_baseline": True,
            "effective_strategy": "baseline_safe_fallback",
            "arbitration": None,
            "allocations": {k: v.to_dict() for k, v in allocations.items()},
            "ledger_entry": isolated_entry.to_dict(),
        }

    def _build_sticky_replay_response(
        self,
        *,
        sticky: dict[str, Any],
        raw_payload: dict[str, Any],
        cleaned: Any,
        guard_result: Any,
        active: Any,
        arbitration: Any,
        allocations: dict[str, Any],
        boundary_decisions: dict[str, Any],
    ) -> dict[str, Any]:
        """Re-issue a receipt for a same-batch retry using the canonical first assignment.

        The retry ledger row and the replay receipt are both stamped with the ORIGINAL
        revision/config hash, so a retry that lands after a release never mixes two
        rule versions.
        """
        original_receipt = json.loads(sticky.get("receipt_json") or "{}")
        batch_key = str(sticky.get("batch_key") or extract_batch_key(raw_payload) or "")
        original_seq = sticky.get("ledger_seq_no")
        retry_receipt_id = receipt_id_for(
            int(sticky["version_id"]), str(sticky["config_hash"]),
            cleaned.request_id, f"{batch_key}:retry:{original_seq}",
        )
        boundary_dict = original_receipt.get("boundary") or {
            "layer_id": sticky.get("layer_id"),
            "selected_mode": sticky.get("boundary_mode"),
            "hash_unit": sticky.get("hash_unit"),
            "entity_key": sticky.get("entity_key"),
            "boundary_key": sticky.get("entity_key"),
            "contention_safe": True,
            "sticky_replay": True,
        }
        arm_dict = original_receipt.get("arm_assignment") or {
            "experiment_id": sticky["experiment_id"],
            "rule_id": sticky.get("rule_id"),
            "layer_id": sticky.get("layer_id"),
            "arm": sticky["arm"],
            "arm_index": int(sticky.get("arm_index", 0)),
            "ratio": float(sticky.get("arm_ratio", 0.0)),
            "bucket": int(sticky["bucket"]),
            "method": "sticky_batch_replay",
        }
        retry_payload = {
            "version_id": int(sticky["version_id"]),
            "receipt_id": retry_receipt_id,
            "original_receipt_id": sticky["receipt_id"],
            "original_ledger_seq_no": original_seq,
            "sticky_replay": True,
            "batch_key": batch_key,
            "arm": sticky["arm"],
            "arm_index": int(sticky.get("arm_index", 0)),
            "arm_ratio": float(sticky.get("arm_ratio", 0.0)),
            "layer_id": sticky.get("layer_id"),
            "boundary": boundary_dict,
            "cleaned_request": cleaned.to_dict(),
            "retry_request_id": cleaned.request_id,
            "current_active_version_id": active.version_id,
            "current_active_config_hash": active.config_hash,
        }
        retry_entry = self._append_and_persist_ledger(
            event_kind=LedgerEventKind.ROUTE_ASSIGNMENT,
            request_id=cleaned.request_id,
            experiment_id=sticky["experiment_id"],
            bucket_id=int(sticky["bucket"]),
            decision=f"STICKY_BATCH_REPLAY_OF_SEQ_{original_seq}",
            config_hash=str(sticky["config_hash"]),
            payload=retry_payload,
        )
        receipt = AssignmentReceipt(
            receipt_id=retry_receipt_id,
            issued_at_utc=retry_entry.recorded_at_utc,
            request_id=cleaned.request_id,
            batch_key=batch_key,
            sticky_replay=True,
            version_id=int(sticky["version_id"]),
            config_hash=str(sticky["config_hash"]),
            experiment_id=str(sticky["experiment_id"]),
            rule_id=str(sticky.get("rule_id") or original_receipt.get("rule_id", "")),
            layer_id=str(sticky.get("layer_id") or original_receipt.get("layer_id", "")),
            arm=str(sticky["arm"]),
            arm_index=int(sticky.get("arm_index", 0)),
            arm_ratio=float(sticky.get("arm_ratio", 0.0)),
            bucket=int(sticky["bucket"]),
            total_buckets=int(original_receipt.get("total_buckets", (active.policy or {}).get("total_buckets", 1000))),
            effective_strategy=str(sticky.get("effective_strategy") or original_receipt.get("effective_strategy", "")),
            isolated_to_baseline=False,
            boundary=boundary_dict,
            arm_assignment=arm_dict,
            ledger_seq_no=retry_entry.seq_no,
            ledger_entry_id=retry_entry.entry_id,
            ledger_entry_hash=retry_entry.entry_hash,
            ledger_config_hash=retry_entry.config_hash,
            original_receipt_id=str(sticky["receipt_id"]),
            retry_of_ledger_seq=int(original_seq) if original_seq is not None else None,
        ).to_dict()
        return {
            "request_id": cleaned.request_id,
            "version_id": int(sticky["version_id"]),
            "config_hash": str(sticky["config_hash"]),
            "active_version_id": active.version_id,
            "active_config_hash": active.config_hash,
            "batch_key": batch_key,
            "sticky_replay": True,
            "receipt_id": receipt["receipt_id"],
            "arm": receipt["arm"],
            "receipt": receipt,
            "arm_assignment": arm_dict,
            "boundary": boundary_dict,
            "boundary_decisions": {k: v.to_dict() for k, v in boundary_decisions.items()},
            "cleaned_request": cleaned.to_dict(),
            "guard_eval": guard_result.to_dict(),
            "isolated_to_baseline": False,
            "effective_strategy": receipt["effective_strategy"],
            "arbitration": arbitration.to_dict(),
            "allocations": {k: v.to_dict() for k, v in allocations.items()},
            "ledger_entry": retry_entry.to_dict(),
        }

    # ------------------------------------------------------------------ ledger queries
    def query_assignments(
        self,
        *,
        experiment_id: str | None = None,
        arm: str | None = None,
        request_id: str | None = None,
        batch_key: str | None = None,
        version_id: int | None = None,
        config_hash: str | None = None,
        layer_id: str | None = None,
        include_isolated: bool = True,
        limit: int = 500,
    ) -> dict[str, Any]:
        """Query the hash-chain ledger for the ACTUAL arm each request was assigned."""
        assignments: list[dict[str, Any]] = []
        for entry in self.ledger.entries():
            if entry.event_kind not in (LedgerEventKind.ROUTE_ASSIGNMENT, LedgerEventKind.OOD_ISOLATION):
                continue
            payload = entry.payload or {}
            if entry.event_kind == LedgerEventKind.OOD_ISOLATION and not include_isolated:
                continue
            boundary = payload.get("boundary") or {}
            record = {
                "seq_no": entry.seq_no,
                "entry_id": entry.entry_id,
                "recorded_at_utc": entry.recorded_at_utc,
                "event_kind": entry.event_kind.value,
                "receipt_id": payload.get("receipt_id"),
                "request_id": entry.request_id,
                "experiment_id": entry.experiment_id,
                "layer_id": payload.get("layer_id") or boundary.get("layer_id"),
                "rule_id": payload.get("primary_rule_id") or boundary.get("rule_id"),
                "version_id": payload.get("version_id"),
                "config_hash": entry.config_hash,
                "bucket_id": entry.bucket_id,
                "arm": payload.get("arm"),
                "arm_index": payload.get("arm_index"),
                "arm_ratio": payload.get("arm_ratio"),
                "batch_key": payload.get("batch_key") or "",
                "sticky_replay": bool(payload.get("sticky_replay")),
                "original_receipt_id": payload.get("original_receipt_id"),
                "boundary_mode": boundary.get("selected_mode") or boundary.get("hash_unit"),
                "hash_unit": boundary.get("hash_unit"),
                "entity_key": boundary.get("entity_key"),
                "decision": entry.decision,
                "entry_hash": entry.entry_hash,
            }
            if experiment_id is not None and record["experiment_id"] != experiment_id:
                continue
            if arm is not None and record["arm"] != arm:
                continue
            if request_id is not None and record["request_id"] != request_id:
                continue
            if batch_key is not None and record["batch_key"] != batch_key:
                continue
            if version_id is not None and int(record["version_id"] or -1) != int(version_id):
                continue
            if config_hash is not None and record["config_hash"] != config_hash:
                continue
            if layer_id is not None and record["layer_id"] != layer_id:
                continue
            assignments.append(record)
        total = len(assignments)
        return {
            "count": total,
            "returned": min(total, int(limit)),
            "filters": {
                "experiment_id": experiment_id,
                "arm": arm,
                "request_id": request_id,
                "batch_key": batch_key,
                "version_id": version_id,
                "config_hash": config_hash,
                "layer_id": layer_id,
                "include_isolated": include_isolated,
            },
            "assignments": assignments[-int(limit):] if limit else assignments,
            "chain_valid": self.ledger.verify_chain().valid,
        }

    def get_receipt(self, receipt_id: str) -> dict[str, Any] | None:
        for entry in self.ledger.entries():
            payload = entry.payload or {}
            if payload.get("receipt_id") == receipt_id or payload.get("original_receipt_id") == receipt_id:
                return {
                    "receipt_id": payload.get("receipt_id"),
                    "original_receipt_id": payload.get("original_receipt_id"),
                    "ledger_seq_no": entry.seq_no,
                    "ledger_entry_id": entry.entry_id,
                    "entry_hash": entry.entry_hash,
                    "config_hash": entry.config_hash,
                    "payload": payload,
                    "entry": entry.to_dict(),
                }
        sticky = self.vault.get_sticky_assignment(f"receipt:{receipt_id}")
        return sticky

    def evaluate_guardrails_and_uplift(
        self,
        telemetry_payload: dict[str, Any],
        target_rollback_version: int = 1,
    ) -> dict[str, Any]:
        active = self._active_revision_or_raise()
        exp_id = str(telemetry_payload["experiment_id"])
        layer_id = str(telemetry_payload.get("layer_id", "layer_room_rank"))

        arms = [ArmTrafficSample.from_dict(a) for a in telemetry_payload.get("arms", [])]
        srm_result = self.srm_probe.check_srm(experiment_id=exp_id, arms=arms)

        ctrl_noshow = [float(v) for v in telemetry_payload.get("control_noshow_series", [])]
        trt_noshow = [float(v) for v in telemetry_payload.get("treatment_noshow_series", [])]
        welford_noshow = self.srm_probe.compare_rates_welford(ctrl_noshow, trt_noshow, metric_name="noshow_rate")

        cohort_raw = telemetry_payload.get("cohort")
        uplift_result = None
        if cohort_raw:
            uplift_result = self.uplift.evaluate_cohort(CohortConversionInput.from_dict(cohort_raw))

        trt_rate = welford_noshow.treatment_stats.mean if welford_noshow.treatment_stats.sample_count > 0 else float(
            telemetry_payload.get("treatment_noshow_rate", 0.0)
        )
        ctrl_rate = welford_noshow.control_stats.mean if welford_noshow.control_stats.sample_count > 0 else float(
            telemetry_payload.get("control_noshow_rate", 0.0)
        )
        sample_count = int(
            telemetry_payload.get("sample_count")
            or (srm_result.total_observed if srm_result.total_observed > 0 else welford_noshow.treatment_stats.sample_count)
        )
        signal = GuardrailSignal(
            experiment_id=exp_id,
            layer_id=layer_id,
            sample_count=sample_count,
            treatment_noshow_rate=trt_rate,
            control_noshow_rate=ctrl_rate,
            cancel_rate=float(telemetry_payload.get("cancel_rate", 0.0)),
            overtime_occupancy_rate=float(telemetry_payload.get("overtime_occupancy_rate", 0.0)),
            srm_triggered=srm_result.srm_detected,
            z_score=welford_noshow.z_score,
        )

        verdict = self.breaker.evaluate(signal, config_hash=active.config_hash)
        self.vault.save_breaker_state(
            experiment_id=exp_id,
            layer_id=layer_id,
            state=verdict.next_state.value,
            trip_reason=",".join(verdict.reason_codes),
            noshow_rate=trt_rate,
            overtime_rate=signal.overtime_occupancy_rate,
            config_hash=active.config_hash,
        )

        rollback_revision = None
        invalidation_broadcast = None
        rollback_voucher = None
        if verdict.should_rollback:
            safe_target = min(target_rollback_version, active.version_id)
            rollback_revision, invalidation_broadcast = self.registry.rollback_to_version(
                expected_version=active.version_id,
                target_version=safe_target,
                actor="noshow_breaker_gate",
                reason=",".join(verdict.reason_codes),
                freeze_experiment_id=exp_id,
            )
            rollback_voucher = self._append_and_persist_ledger(
                event_kind=LedgerEventKind.BREAKER_ROLLBACK,
                request_id=f"breaker-{exp_id}-v{rollback_revision.version_id}",
                experiment_id=exp_id,
                bucket_id=0,
                decision=f"ROLLBACK_TO_V{safe_target}",
                config_hash=rollback_revision.config_hash,
                payload={
                    "reason_codes": list(verdict.reason_codes),
                    "previous_version": active.version_id,
                    "new_version": rollback_revision.version_id,
                    "invalidated_subsystems": list(invalidation_broadcast.invalidated_subsystems),
                },
            )

        return {
            "experiment_id": exp_id,
            "srm_check": srm_result.to_dict(),
            "welford_noshow": welford_noshow.to_dict(),
            "uplift_eval": uplift_result.to_dict() if uplift_result else None,
            "breaker_verdict": verdict.to_dict(),
            "rollback_revision": rollback_revision.to_dict() if rollback_revision else None,
            "invalidation_broadcast": invalidation_broadcast.to_dict() if invalidation_broadcast else None,
            "rollback_voucher": rollback_voucher.to_dict() if rollback_voucher else None,
        }

    def publish_policy(
        self,
        expected_version: int,
        policy: dict[str, Any],
        layers: list[dict[str, Any]],
        actor: str = "admin_scheduler",
        reason: str = "policy_update",
    ) -> dict[str, Any]:
        revision, broadcast = self.registry.publish_revision(
            RevisionPublishRequest(
                expected_version=expected_version,
                policy=policy,
                layers=layers,
                actor=actor,
                reason=reason,
                status="ACTIVE",
            )
        )
        self._sync_policy_settings(revision.policy)
        entry = self._append_and_persist_ledger(
            event_kind=LedgerEventKind.POLICY_PUBLISH,
            request_id=f"publish-v{revision.version_id}",
            experiment_id="registry",
            bucket_id=0,
            decision=f"PUBLISHED_V{revision.version_id}",
            config_hash=revision.config_hash,
            payload={
                "version_id": revision.version_id,
                "actor": actor,
                "reason": reason,
                "invalidated_subsystems": list(broadcast.invalidated_subsystems),
            },
        )
        return {
            "revision": revision.to_dict(),
            "invalidation_broadcast": broadcast.to_dict(),
            "ledger_entry": entry.to_dict(),
        }

    def export_ledger_snapshot(self, target_path: str | Path) -> dict[str, Any]:
        active = self.registry.get_active_revision()
        cfg_hash = active.config_hash if active else self.ledger.active_config_hash
        receipt = self.ledger.export_snapshot_atomic(target_path, config_hash=cfg_hash)
        return receipt.to_dict()

    def run_sample_batch(self, sample_dir: str | Path) -> dict[str, Any]:
        base = Path(sample_dir)
        req_doc = json.loads((base / "meeting_requests_mixed.json").read_text(encoding="utf-8"))
        srm_doc = json.loads((base / "srm_noshow_dirty.json").read_text(encoding="utf-8"))
        uplift_doc = json.loads((base / "uplift_overlap_dirty.json").read_text(encoding="utf-8"))

        routed = [self.route_meeting_request(item) for item in req_doc.get("requests", [])]
        guardrail_reports = [self.evaluate_guardrails_and_uplift(item) for item in srm_doc.get("telemetry_batches", [])]
        uplift_reports = [
            self.uplift.evaluate_cohort(CohortConversionInput.from_dict(item)).to_dict()
            for item in uplift_doc.get("cohorts", [])
        ]
        overlap_rules = [ExperimentLayerRule.from_dict(r) for r in uplift_doc.get("candidate_layers", [])]
        overlap_issues = [issue.to_dict() for issue in self.matrix.detect_window_overlaps(overlap_rules)]
        chain_verify = self.ledger.verify_chain().to_dict()

        return {
            "active_revision": self._active_revision_or_raise().to_dict(),
            "routed_count": len(routed),
            "isolated_count": sum(1 for r in routed if r["isolated_to_baseline"]),
            "routed_requests": routed,
            "guardrail_reports": guardrail_reports,
            "uplift_reports": uplift_reports,
            "overlap_issues": overlap_issues,
            "ledger_verification": chain_verify,
            "cache_epochs": self.vault.list_cache_epochs(),
        }
