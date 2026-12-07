from __future__ import annotations

from .contracts import (
    BreakerAction,
    BreakerSnapshot,
    BreakerState,
    BreakerVerdict,
    GuardrailSignal,
    GuardrailThresholds,
)


class NoshowBreakerGateService:
    """State-machine circuit breaker guarding meeting room recommendations against no-show and overtime spikes."""

    def __init__(self, default_thresholds: GuardrailThresholds | None = None) -> None:
        self._default_thresholds = default_thresholds or GuardrailThresholds()
        self._snapshots: dict[str, BreakerSnapshot] = {}
        self._threshold_cache: dict[str, GuardrailThresholds] = {}
        self._active_config_hash: str = ""
        self._invalidation_count: int = 0

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    @property
    def invalidation_count(self) -> int:
        return self._invalidation_count

    def cache_stats(self) -> dict[str, int | str]:
        return {
            "active_config_hash": self._active_config_hash,
            "cached_thresholds": len(self._threshold_cache),
            "tracked_experiments": len(self._snapshots),
            "invalidation_count": self._invalidation_count,
        }

    def invalidate_for_config_hash(self, new_config_hash: str) -> int:
        cleared = len(self._threshold_cache)
        self._threshold_cache.clear()
        self._active_config_hash = new_config_hash
        self._invalidation_count += 1
        return cleared

    def set_thresholds_for_hash(self, config_hash: str, thresholds: GuardrailThresholds) -> None:
        self._active_config_hash = config_hash
        self._threshold_cache[config_hash] = thresholds

    def get_snapshot(self, experiment_id: str) -> BreakerSnapshot:
        return self._snapshots.get(
            experiment_id,
            BreakerSnapshot(
                experiment_id=experiment_id,
                state=BreakerState.CLOSED,
                consecutive_breaches=0,
                last_config_hash=self._active_config_hash,
            ),
        )

    def force_state(self, experiment_id: str, state: BreakerState, config_hash: str, reason: str) -> BreakerSnapshot:
        snap = BreakerSnapshot(
            experiment_id=experiment_id,
            state=state,
            consecutive_breaches=0 if state == BreakerState.CLOSED else 1,
            last_config_hash=config_hash,
            last_reason_codes=(reason,),
        )
        self._snapshots[experiment_id] = snap
        return snap

    def evaluate(
        self,
        signal: GuardrailSignal,
        thresholds: GuardrailThresholds | None = None,
        config_hash: str = "default",
    ) -> BreakerVerdict:
        if thresholds is not None and config_hash:
            self._threshold_cache[config_hash] = thresholds
            self._active_config_hash = config_hash
        eff = thresholds or self._threshold_cache.get(config_hash) or self._default_thresholds

        prev = self.get_snapshot(signal.experiment_id)
        noshow_delta = signal.treatment_noshow_rate - signal.control_noshow_rate
        margins = {
            "noshow_rate_margin": signal.treatment_noshow_rate - eff.max_noshow_rate,
            "noshow_delta_margin": noshow_delta - eff.max_noshow_delta_over_control,
            "cancel_rate_margin": signal.cancel_rate - eff.max_cancel_rate,
            "overtime_rate_margin": signal.overtime_occupancy_rate - eff.max_overtime_occupancy_rate,
        }

        reasons: list[str] = []
        if signal.srm_triggered:
            reasons.append("SRM_ALLOCATION_MISMATCH")
        if signal.treatment_noshow_rate >= eff.hard_noshow_cap:
            reasons.append("HARD_NOSHOW_CAP_BREACHED")
        elif signal.treatment_noshow_rate > eff.max_noshow_rate:
            reasons.append("NOSHOW_RATE_EXCEEDED")
        if noshow_delta > eff.max_noshow_delta_over_control:
            reasons.append("NOSHOW_DELTA_OVER_CONTROL_EXCEEDED")
        if signal.cancel_rate > eff.max_cancel_rate:
            reasons.append("CANCEL_RATE_EXCEEDED")
        if signal.overtime_occupancy_rate > eff.max_overtime_occupancy_rate:
            reasons.append("OVERTIME_OCCUPANCY_EXCEEDED")

        if prev.state == BreakerState.OPEN_ROLLED_BACK:
            if not reasons and signal.sample_count >= eff.min_samples_for_trip:
                next_state = BreakerState.HALF_OPEN_PROBE
                action = BreakerAction.KEEP_RUNNING
                next_breaches = 0
                should_rollback = False
                reasons.append("ELIGIBLE_FOR_HALF_OPEN_PROBE")
            else:
                next_state = BreakerState.OPEN_ROLLED_BACK
                action = BreakerAction.HOLD_BASELINE
                next_breaches = prev.consecutive_breaches
                should_rollback = False
                if not reasons:
                    reasons.append("BREAKER_OPEN_HOLD_BASELINE")
            self._snapshots[signal.experiment_id] = BreakerSnapshot(
                experiment_id=signal.experiment_id,
                state=next_state,
                consecutive_breaches=next_breaches,
                last_config_hash=config_hash,
                last_reason_codes=tuple(reasons),
            )
            return BreakerVerdict(
                experiment_id=signal.experiment_id,
                layer_id=signal.layer_id,
                previous_state=prev.state,
                next_state=next_state,
                action=action,
                should_rollback=should_rollback,
                reason_codes=tuple(reasons),
                breach_margins=margins,
                config_hash=config_hash,
            )

        severe_immediate = signal.srm_triggered or (signal.treatment_noshow_rate >= eff.hard_noshow_cap)
        if not reasons:
            next_state = BreakerState.CLOSED
            action = (
                BreakerAction.RECOVER_TO_CLOSED
                if prev.state == BreakerState.HALF_OPEN_PROBE
                else BreakerAction.KEEP_RUNNING
            )
            next_breaches = 0
            should_rollback = False
            reasons.append("GUARDRAILS_HEALTHY")
        elif signal.sample_count < eff.min_samples_for_trip and not severe_immediate:
            next_state = BreakerState.WATCHING
            action = BreakerAction.ENTER_WATCH
            next_breaches = prev.consecutive_breaches + 1
            should_rollback = False
            reasons.append("INSUFFICIENT_SAMPLES_HOLD_WATCH")
        else:
            next_breaches = prev.consecutive_breaches + 1
            if prev.state == BreakerState.HALF_OPEN_PROBE or severe_immediate or len(reasons) >= 2 or next_breaches >= eff.consecutive_watch_limit:
                next_state = BreakerState.OPEN_ROLLED_BACK
                action = BreakerAction.TRIP_ROLLBACK
                should_rollback = True
            else:
                next_state = BreakerState.WATCHING
                action = BreakerAction.ENTER_WATCH
                should_rollback = False

        self._snapshots[signal.experiment_id] = BreakerSnapshot(
            experiment_id=signal.experiment_id,
            state=next_state,
            consecutive_breaches=next_breaches,
            last_config_hash=config_hash,
            last_reason_codes=tuple(reasons),
        )
        return BreakerVerdict(
            experiment_id=signal.experiment_id,
            layer_id=signal.layer_id,
            previous_state=prev.state,
            next_state=next_state,
            action=action,
            should_rollback=should_rollback,
            reason_codes=tuple(reasons),
            breach_margins=margins,
            config_hash=config_hash,
        )
