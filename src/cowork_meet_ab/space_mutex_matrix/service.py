from __future__ import annotations

from datetime import datetime, timezone
from typing import Iterable

from .contracts import (
    PRIORITY_TIER_RANK,
    ArbitrationDecision,
    ExperimentLayerRule,
    LayerConflictRecord,
    PriorityTier,
    WindowOverlapIssue,
)


def parse_utc_epoch(timestamp_str: str) -> float:
    """Parses ISO-8601 timestamps (including 'Z' and explicit offsets) to UTC epoch seconds."""
    text = timestamp_str.strip()
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).timestamp()


def _rule_sort_key(rule: ExperimentLayerRule) -> tuple[int, int, str, str]:
    return (
        PRIORITY_TIER_RANK[rule.tier],
        -rule.priority_weight,
        rule.layer_id,
        rule.rule_id,
    )


class SpaceMutexMatrixService:
    """Arbitrates experiment layer conflicts with deterministic priority tiers and half-open UTC windows."""

    def __init__(self) -> None:
        self._compiled_cache: dict[str, list[tuple[ExperimentLayerRule, float, float]]] = {}
        self._active_config_hash: str = ""
        self._invalidation_count: int = 0
        self._cache_hits: int = 0
        self._cache_misses: int = 0

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    @property
    def invalidation_count(self) -> int:
        return self._invalidation_count

    def cache_stats(self) -> dict[str, int | str]:
        return {
            "active_config_hash": self._active_config_hash,
            "cached_entries": len(self._compiled_cache),
            "invalidation_count": self._invalidation_count,
            "cache_hits": self._cache_hits,
            "cache_misses": self._cache_misses,
        }

    def invalidate_for_config_hash(self, new_config_hash: str) -> int:
        removed = len(self._compiled_cache)
        self._compiled_cache.clear()
        self._active_config_hash = new_config_hash
        self._invalidation_count += 1
        return removed

    def _compile_rules(
        self,
        rules: Iterable[ExperimentLayerRule],
        config_hash: str,
    ) -> tuple[list[tuple[ExperimentLayerRule, float, float]], bool]:
        if config_hash and config_hash == self._active_config_hash and config_hash in self._compiled_cache:
            self._cache_hits += 1
            return self._compiled_cache[config_hash], True

        self._cache_misses += 1
        compiled: list[tuple[ExperimentLayerRule, float, float]] = []
        for rule in sorted(rules, key=_rule_sort_key):
            start_epoch = parse_utc_epoch(rule.start_utc)
            end_epoch = parse_utc_epoch(rule.end_utc)
            if end_epoch <= start_epoch:
                raise ValueError(f"invalid half-open window for rule {rule.rule_id}: {rule.start_utc} >= {rule.end_utc}")
            if rule.bucket_end <= rule.bucket_start:
                raise ValueError(f"invalid half-open bucket span for rule {rule.rule_id}")
            compiled.append((rule, start_epoch, end_epoch))

        if config_hash:
            self._active_config_hash = config_hash
            self._compiled_cache[config_hash] = compiled
        return compiled, False

    def detect_window_overlaps(self, rules: Iterable[ExperimentLayerRule]) -> list[WindowOverlapIssue]:
        compiled = []
        for rule in rules:
            if not rule.enabled:
                continue
            start_ep = parse_utc_epoch(rule.start_utc)
            end_ep = parse_utc_epoch(rule.end_utc)
            compiled.append((rule, start_ep, end_ep))

        compiled.sort(key=lambda item: (item[0].layer_id, item[0].mutex_domain, item[1], item[0].rule_id))
        issues: list[WindowOverlapIssue] = []
        n = len(compiled)
        for i in range(n):
            r1, s1, e1 = compiled[i]
            if r1.tier == PriorityTier.EMERGENCY_FREEZE:
                continue
            for j in range(i + 1, n):
                r2, s2, e2 = compiled[j]
                if r2.tier == PriorityTier.EMERGENCY_FREEZE:
                    continue
                if r1.layer_id != r2.layer_id or r1.mutex_domain != r2.mutex_domain:
                    continue
                time_start = max(s1, s2)
                time_end = min(e1, e2)
                if time_start >= time_end:
                    continue
                b_start = max(r1.bucket_start, r2.bucket_start)
                b_end = min(r1.bucket_end, r2.bucket_end)
                if b_start < b_end:
                    ordered_ids = sorted((r1.rule_id, r2.rule_id))
                    issues.append(
                        WindowOverlapIssue(
                            layer_id=r1.layer_id,
                            mutex_domain=r1.mutex_domain,
                            rule_a=ordered_ids[0],
                            rule_b=ordered_ids[1],
                            overlap_start_epoch=time_start,
                            overlap_end_epoch=time_end,
                            bucket_overlap_start=b_start,
                            bucket_overlap_end=b_end,
                        )
                    )
        return issues

    def arbitrate(
        self,
        rules: Iterable[ExperimentLayerRule],
        buckets_by_layer: dict[str, int],
        query_time_utc: str,
        config_hash: str = "default",
    ) -> ArbitrationDecision:
        query_epoch = parse_utc_epoch(query_time_utc)
        compiled, cache_hit = self._compile_rules(rules, config_hash)
        overlap_issues = tuple(self.detect_window_overlaps(r for r, _, _ in compiled))

        matching: list[ExperimentLayerRule] = []
        for rule, start_ep, end_ep in compiled:
            if not rule.enabled:
                continue
            # Strictly half-open [start, end) time check
            if not (start_ep <= query_epoch < end_ep):
                continue
            bucket = buckets_by_layer.get(rule.layer_id)
            if rule.tier == PriorityTier.EMERGENCY_FREEZE:
                if bucket is None or (rule.bucket_start <= bucket < rule.bucket_end):
                    matching.append(rule)
                continue
            if bucket is None:
                continue
            if rule.bucket_start <= bucket < rule.bucket_end:
                matching.append(rule)

        diagnostics: list[str] = []
        if overlap_issues:
            diagnostics.append("TIME_WINDOW_OVERLAP_DETECTED")

        if not matching:
            diagnostics.append("NO_MATCHING_RULE_DEFAULT_BASELINE")
            return ArbitrationDecision(
                config_hash=config_hash,
                query_epoch_utc=query_epoch,
                primary_rule=None,
                active_orthogonal_rules=(),
                suppressed_rules=(),
                conflicts=(),
                overlap_issues=overlap_issues,
                effective_strategy="baseline_safe_fallback",
                diagnostic_codes=tuple(diagnostics),
                cache_hit=cache_hit,
            )

        sorted_matches = sorted(matching, key=_rule_sort_key)
        primary = sorted_matches[0]
        suppressed: list[ExperimentLayerRule] = []
        conflicts: list[LayerConflictRecord] = []
        active_orthogonal: list[ExperimentLayerRule] = []

        if primary.tier == PriorityTier.EMERGENCY_FREEZE:
            diagnostics.append("EMERGENCY_FREEZE_ACTIVE")
            for other in sorted_matches[1:]:
                suppressed.append(other)
                conflicts.append(
                    LayerConflictRecord(
                        winning_rule_id=primary.rule_id,
                        suppressed_rule_id=other.rule_id,
                        winning_tier=primary.tier.value,
                        suppressed_tier=other.tier.value,
                        reason_code="SUPPRESSED_BY_EMERGENCY_FREEZE",
                    )
                )
        else:
            seen_mutex_domains: dict[str, ExperimentLayerRule] = {primary.mutex_domain: primary}
            if primary.tier == PriorityTier.ORTHOGONAL_LAYER:
                active_orthogonal.append(primary)
            for candidate in sorted_matches[1:]:
                if candidate.tier == PriorityTier.BASELINE_FALLBACK:
                    suppressed.append(candidate)
                    conflicts.append(
                        LayerConflictRecord(
                            winning_rule_id=primary.rule_id,
                            suppressed_rule_id=candidate.rule_id,
                            winning_tier=primary.tier.value,
                            suppressed_tier=candidate.tier.value,
                            reason_code="BASELINE_PREEMPTED_BY_ACTIVE_EXPERIMENT",
                        )
                    )
                    continue

                domain_winner = seen_mutex_domains.get(candidate.mutex_domain)
                if domain_winner is not None:
                    suppressed.append(candidate)
                    conflicts.append(
                        LayerConflictRecord(
                            winning_rule_id=domain_winner.rule_id,
                            suppressed_rule_id=candidate.rule_id,
                            winning_tier=domain_winner.tier.value,
                            suppressed_tier=candidate.tier.value,
                            reason_code="MUTEX_DOMAIN_CONFLICT",
                        )
                    )
                    continue

                if candidate.tier == PriorityTier.MUTEX_DOMAIN_EXCLUSIVE:
                    if primary.tier == PriorityTier.MUTEX_DOMAIN_EXCLUSIVE:
                        suppressed.append(candidate)
                        conflicts.append(
                            LayerConflictRecord(
                                winning_rule_id=primary.rule_id,
                                suppressed_rule_id=candidate.rule_id,
                                winning_tier=primary.tier.value,
                                suppressed_tier=candidate.tier.value,
                                reason_code="EXCLUSIVE_TIER_PREEMPTED",
                            )
                        )
                        continue
                    seen_mutex_domains[candidate.mutex_domain] = candidate
                elif candidate.tier == PriorityTier.ORTHOGONAL_LAYER:
                    seen_mutex_domains[candidate.mutex_domain] = candidate
                    active_orthogonal.append(candidate)

        if conflicts:
            diagnostics.append("RULE_CONFLICT_RESOLVED")

        strategies = [primary.strategy] + [
            r.strategy for r in active_orthogonal if r.rule_id != primary.rule_id
        ]
        effective_strategy = "+".join(strategies)

        return ArbitrationDecision(
            config_hash=config_hash,
            query_epoch_utc=query_epoch,
            primary_rule=primary,
            active_orthogonal_rules=tuple(active_orthogonal),
            suppressed_rules=tuple(suppressed),
            conflicts=tuple(conflicts),
            overlap_issues=overlap_issues,
            effective_strategy=effective_strategy,
            diagnostic_codes=tuple(diagnostics),
            cache_hit=cache_hit,
        )
