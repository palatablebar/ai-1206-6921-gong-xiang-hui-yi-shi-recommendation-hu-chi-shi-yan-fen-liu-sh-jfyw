from __future__ import annotations

import dataclasses
from typing import Any

from cowork_meet_ab.room_req_router.contracts import CleanedRoomRequest, LayerHashSpec
from cowork_meet_ab.room_req_router.service import RoomReqRouterService

from .contracts import (
    BOUNDARY_HIERARCHY_FINE_TO_COARSE,
    CONTENTION_SAFE_MODES,
    MODE_CAMPUS,
    MODE_CAMPUS_FLOOR_TIME_CELL,
    MODE_CAMPUS_TIME_CELL,
    MODE_CAMPUS_TIER_TIME_CELL,
    MODE_REQUESTER,
    PERSON_LEVEL_MODES,
    BoundaryCandidate,
    BoundaryDecision,
    BoundarySampleInventory,
    BoundarySelectionReason as Reason,
    ShardingBoundaryConfig,
    resolve_arm_for_bucket,
)


class ShuntBoundaryService:
    """Decides the deterministic sharding boundary and resolves ratio-based arms.

    The boundary is chosen from two inputs:

    * **房源竞争 (room competition)**: experiments whose strategy changes room
      recommendation over a shared campus inventory must randomize the whole
      contention pool ``campus × time-cell`` together; per-requester hashing is
      rejected for them because treatment/control users would compete for the same
      rooms and contaminate each other (串组).
    * **可用样本 (available samples)**: candidate granularities are evaluated against
      ledger/context cluster counts. Whole-campus assignment is rejected when the
      campus-level cluster count cannot populate both arms for a small-traffic
      experiment; the campus×time-cell boundary yields far more independent units
      while keeping every competing group in one arm.
    """

    def __init__(self, router: RoomReqRouterService | None = None) -> None:
        self.router = router or RoomReqRouterService()

    # ------------------------------------------------------------------ classify
    def classify_contention(
        self,
        rule: Any,
        config: ShardingBoundaryConfig,
        override: dict[str, Any] | None = None,
    ) -> bool:
        override = override or {}
        rule_sharding = dict(getattr(rule, "sharding", None) or {})
        explicit = rule_sharding.get("contention", override.get("contention"))
        if explicit is not None:
            return bool(explicit)
        domain = str(getattr(rule, "mutex_domain", "") or "")
        if domain in config.contention_domains:
            return True
        # Mutex-domain rules arbitrate over the same shared inventory/traffic pool;
        # for a room recommendation engine that pool is the room competition set.
        tier = getattr(rule, "tier", None)
        tier_value = getattr(tier, "value", tier)
        if str(tier_value) == "MUTEX_DOMAIN_EXCLUSIVE":
            return True
        strategy = str(getattr(rule, "strategy", "") or "").lower()
        return any(keyword in strategy for keyword in config.contention_keywords)

    def _explicit_mode(
        self,
        rule: Any,
        config: ShardingBoundaryConfig,
        override: dict[str, Any],
    ) -> tuple[str | None, str]:
        rule_sharding = dict(getattr(rule, "sharding", None) or {})
        for source, raw in (("rule_sharding", rule_sharding), ("layer_override", override)):
            mode = raw.get("boundary_mode") or raw.get("hash_unit")
            if mode:
                mode = str(mode)
                if mode in CONTENTION_SAFE_MODES or mode in PERSON_LEVEL_MODES or mode in {
                    "campus_dept",
                    "batch_key",
                }:
                    return mode, source
        return None, ""

    # ------------------------------------------------------------------ keys
    def entity_key_for(
        self,
        cleaned: CleanedRoomRequest,
        mode: str,
        cell_minutes: int,
        slot_time_utc: str = "",
    ) -> str:
        return self.router.resolve_hash_entity(
            cleaned,
            mode,
            time_cell_minutes=cell_minutes,
            slot_time_utc=slot_time_utc,
        )

    def dimensions_for_mode(self, mode: str) -> tuple[str, ...]:
        return {
            MODE_REQUESTER: ("requester_id",),
            "request_id": ("request_id",),
            "campus_dept": ("campus_id", "dept_code"),
            MODE_CAMPUS: ("campus_id",),
            MODE_CAMPUS_TIME_CELL: ("campus_id", "slot_time_cell"),
            MODE_CAMPUS_FLOOR_TIME_CELL: ("campus_id", "floor_zone", "slot_time_cell"),
            MODE_CAMPUS_TIER_TIME_CELL: ("campus_id", "room_size_tier", "slot_time_cell"),
            "batch_key": ("batch_key",),
        }.get(mode, (mode,))

    # ------------------------------------------------------------------ candidates
    def _cluster_count(
        self,
        mode: str,
        inventory: BoundarySampleInventory | None,
        cell_minutes: int,
        slot_time_utc: str,
    ) -> int | None:
        if inventory is None:
            return None
        observed = inventory.observed_keys_by_mode.get(mode)
        if observed is not None:
            return len(observed)
        if not inventory.contexts:
            return None
        keys: set[str] = set()
        for ctx in inventory.contexts:
            try:
                cleaned = (
                    ctx
                    if isinstance(ctx, CleanedRoomRequest)
                    else self.router.clean_request(ctx)
                )
                keys.add(self.entity_key_for(cleaned, mode, cell_minutes, slot_time_utc))
            except Exception:
                continue
        return len(keys)

    def _build_candidate(
        self,
        mode: str,
        cleaned: CleanedRoomRequest,
        config: ShardingBoundaryConfig,
        inventory: BoundarySampleInventory | None,
        slot_time_utc: str,
        *,
        sufficient: bool = True,
        reasons: tuple[str, ...] = (),
    ) -> BoundaryCandidate:
        entity_key = self.entity_key_for(cleaned, mode, config.time_cell_minutes, slot_time_utc)
        cluster_count = self._cluster_count(mode, inventory, config.time_cell_minutes, slot_time_utc)
        sample_count = len(inventory.contexts) if inventory is not None and inventory.contexts else None
        arm_counts = dict((inventory.observed_arm_counts or {}).get(mode, {})) if inventory else {}
        cand_reasons = list(reasons)
        if mode in PERSON_LEVEL_MODES:
            cand_reasons.append(Reason.PERSON_LEVEL_REJECTED_FOR_CONTENTION.value)
        return BoundaryCandidate(
            mode=mode,
            hash_unit=mode,
            entity_key=entity_key,
            dimensions=self.dimensions_for_mode(mode),
            contention_safe=mode in CONTENTION_SAFE_MODES,
            cluster_count=cluster_count,
            sample_count=sample_count,
            predicted_arm_counts=arm_counts,
            sufficient=sufficient,
            reason_codes=tuple(cand_reasons),
        )

    # ------------------------------------------------------------------ main
    def resolve_boundary(
        self,
        *,
        rule: Any,
        cleaned: CleanedRoomRequest,
        config: ShardingBoundaryConfig | dict[str, Any] | None = None,
        inventory: BoundarySampleInventory | None = None,
        slot_time_utc: str = "",
    ) -> BoundaryDecision:
        cfg = config if isinstance(config, ShardingBoundaryConfig) else ShardingBoundaryConfig.from_policy(config or {})
        override = cfg.override_for_layer(getattr(rule, "layer_id", ""))
        contention = self.classify_contention(rule, cfg, override)
        explicit_mode, explicit_source = self._explicit_mode(rule, cfg, override)

        reasons: list[str] = []
        candidates: list[BoundaryCandidate] = []

        if not contention:
            selected = explicit_mode or cfg.default_mode
            if selected in PERSON_LEVEL_MODES or selected in {"campus_dept", "batch_key"}:
                reasons.append(Reason.NON_CONTENTION_PERSON_LEVEL_OK.value)
                config_source = explicit_source or "policy_default"
            elif selected == MODE_CAMPUS:
                reasons.append(Reason.EXPLICIT_POLICY_MODE.value)
                config_source = explicit_source or "policy_default"
            else:
                reasons.append(Reason.EXPLICIT_RULE_OVERRIDE.value)
                config_source = explicit_source or "policy_default"
            candidates.append(
                self._build_candidate(
                    selected, cleaned, cfg, inventory, slot_time_utc, sufficient=True,
                )
            )
            return BoundaryDecision(
                layer_id=rule.layer_id,
                rule_id=rule.rule_id,
                experiment_id=rule.experiment_id,
                selected_mode=selected,
                hash_unit=selected,
                entity_key=candidates[0].entity_key,
                boundary_key=candidates[0].entity_key,
                dimensions=candidates[0].dimensions,
                time_cell_minutes=cfg.time_cell_minutes,
                contention_required=False,
                contention_safe=selected in CONTENTION_SAFE_MODES or selected in PERSON_LEVEL_MODES,
                reason_codes=tuple(reasons),
                candidates=tuple(candidates),
                config_source=config_source,
            )

        # Contention experiment: person-level is inadmissible.
        if explicit_mode in PERSON_LEVEL_MODES:
            # Configuration explicitly asks for person-level on a contention experiment:
            # honor the explicit pin but flag the contamination risk loudly.
            reasons.append(Reason.PERSON_LEVEL_REJECTED_FOR_CONTENTION.value)
            reasons.append("EXPLICIT_PERSON_MODE_OVERRIDE_RISK_ACCEPTED")
            selected = explicit_mode
            config_source = explicit_source
            candidates.append(
                self._build_candidate(selected, cleaned, cfg, inventory, slot_time_utc, sufficient=True)
            )
            return BoundaryDecision(
                layer_id=rule.layer_id,
                rule_id=rule.rule_id,
                experiment_id=rule.experiment_id,
                selected_mode=selected,
                hash_unit=selected,
                entity_key=candidates[0].entity_key,
                boundary_key=candidates[0].entity_key,
                dimensions=candidates[0].dimensions,
                time_cell_minutes=cfg.time_cell_minutes,
                contention_required=True,
                contention_safe=False,
                reason_codes=tuple(reasons),
                candidates=tuple(candidates),
                config_source=config_source,
            )

        # Evaluate the full contention-safe hierarchy for the decision record.
        evaluation: dict[str, BoundaryCandidate] = {}
        for mode in BOUNDARY_HIERARCHY_FINE_TO_COARSE:
            cand = self._build_candidate(mode, cleaned, cfg, inventory, slot_time_utc)
            evaluation[mode] = cand
            candidates.append(cand)

        campus_cand = evaluation[MODE_CAMPUS]
        cell_cand = evaluation[MODE_CAMPUS_TIME_CELL]

        campus_adequate = (
            campus_cand.cluster_count is None
            or campus_cand.cluster_count >= cfg.campus_min_clusters
        )
        cell_adequate = (
            cell_cand.cluster_count is None
            or cell_cand.cluster_count >= cfg.min_clusters
        )
        if campus_cand.cluster_count is not None and not campus_adequate:
            evaluation[MODE_CAMPUS] = dataclasses.replace(
                campus_cand,
                sufficient=False,
                reason_codes=campus_cand.reason_codes
                + (Reason.CAMPUS_MODE_SAMPLE_INADEQUATE.value,),
            )
            candidates = [evaluation[m] for m in BOUNDARY_HIERARCHY_FINE_TO_COARSE]
            reasons.append(Reason.CAMPUS_MODE_SAMPLE_INADEQUATE.value)

        if inventory is None or (
            inventory.cluster_count(MODE_CAMPUS_TIME_CELL) is None
            and not inventory.contexts
        ):
            reasons.append(Reason.SAMPLE_PROFILE_NOT_PROVIDED.value)

        # Choose selected mode. Explicit safe pin wins (rule/override/policy contention_mode).
        preferred = explicit_mode or cfg.contention_mode or MODE_CAMPUS_TIME_CELL
        if preferred not in CONTENTION_SAFE_MODES:
            preferred = MODE_CAMPUS_TIME_CELL

        if preferred == MODE_CAMPUS and not campus_adequate:
            selected = MODE_CAMPUS_TIME_CELL
            reasons.append(
                Reason.CONTENTION_CELL_BALANCES_COMPETITION_AND_SAMPLES.value
            )
            config_source = "sample_driven_fallback"
        elif explicit_mode and explicit_mode in CONTENTION_SAFE_MODES:
            selected = explicit_mode
            config_source = explicit_source or "explicit"
            reasons.append(Reason.EXPLICIT_RULE_OVERRIDE.value if explicit_source == "rule_sharding"
                           else Reason.EXPLICIT_POLICY_MODE.value)
        elif preferred in {MODE_CAMPUS_FLOOR_TIME_CELL, MODE_CAMPUS_TIER_TIME_CELL}:
            # Finer competition segmentation only via explicit configuration.
            selected = preferred
            config_source = explicit_source or "policy_default"
            reasons.append(Reason.FINER_CANDIDATE_MEETS_SAMPLE_THRESHOLD.value)
        elif preferred == MODE_CAMPUS:
            selected = MODE_CAMPUS
            config_source = explicit_source or "policy_default"
            reasons.append(Reason.EXPLICIT_POLICY_MODE.value)
        else:
            selected = MODE_CAMPUS_TIME_CELL
            config_source = "policy_default"
            reasons.append(
                Reason.CONTENTION_CELL_BALANCES_COMPETITION_AND_SAMPLES.value
            )

        if not cell_adequate and selected == MODE_CAMPUS_TIME_CELL:
            reasons.append(Reason.SAMPLE_BELOW_THRESHOLD_DEGRADED.value)

        selected_cand = evaluation[selected]
        return BoundaryDecision(
            layer_id=rule.layer_id,
            rule_id=rule.rule_id,
            experiment_id=rule.experiment_id,
            selected_mode=selected,
            hash_unit=selected,
            entity_key=selected_cand.entity_key,
            boundary_key=selected_cand.entity_key,
            dimensions=selected_cand.dimensions,
            time_cell_minutes=cfg.time_cell_minutes,
            contention_required=True,
            contention_safe=True,
            reason_codes=tuple(dict.fromkeys(reasons)),
            candidates=tuple(candidates),
            config_source=config_source,
        )

    # ------------------------------------------------------------------ specs/arms
    def build_hash_spec(
        self,
        decision: BoundaryDecision,
        salt: str,
        total_buckets: int,
        slot_time_utc: str = "",
    ) -> LayerHashSpec:
        return LayerHashSpec(
            layer_id=decision.layer_id,
            salt=salt,
            total_buckets=total_buckets,
            hash_unit=decision.hash_unit,
            time_cell_minutes=decision.time_cell_minutes,
            slot_time_utc=slot_time_utc,
        )

    def resolve_arm(self, rule: Any, bucket: int, total_buckets: int) -> Any:
        return resolve_arm_for_bucket(
            experiment_id=str(rule.experiment_id),
            rule_id=str(rule.rule_id),
            layer_id=str(rule.layer_id),
            expected_split=dict(getattr(rule, "expected_split", None) or {}),
            bucket=int(bucket),
            total_buckets=int(total_buckets),
            gate_start=int(rule.bucket_start),
            gate_end=int(rule.bucket_end),
        )

    def plan_layer(
        self,
        *,
        layer_id: str,
        layer_rules: list[Any],
        cleaned: CleanedRoomRequest,
        config: ShardingBoundaryConfig | dict[str, Any] | None,
        total_buckets: int,
        inventory: BoundarySampleInventory | None = None,
        slot_time_utc: str = "",
    ) -> tuple[BoundaryDecision, LayerHashSpec]:
        """Resolve one boundary + hash spec for a whole layer (shared by its rules)."""
        representative = sorted(
            layer_rules,
            key=lambda r: (int(getattr(r, "priority_weight", 0)), str(getattr(r, "rule_id", ""))),
            reverse=True,
        )[0]
        decision = self.resolve_boundary(
            rule=representative,
            cleaned=cleaned,
            config=config,
            inventory=inventory,
            slot_time_utc=slot_time_utc,
        )
        spec = self.build_hash_spec(
            decision,
            salt=str(representative.salt),
            total_buckets=total_buckets,
            slot_time_utc=slot_time_utc,
        )
        return decision, spec
