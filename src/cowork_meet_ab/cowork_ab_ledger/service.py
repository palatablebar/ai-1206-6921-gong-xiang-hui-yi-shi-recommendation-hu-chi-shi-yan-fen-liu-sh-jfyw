from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .contracts import (
    GENESIS_HASH,
    LedgerEntry,
    LedgerEventKind,
    LedgerExportReceipt,
    LedgerVerifyReport,
)


def compute_entry_hash(
    seq_no: int,
    entry_id: str,
    event_kind: LedgerEventKind,
    request_id: str,
    experiment_id: str,
    bucket_id: int,
    decision: str,
    config_hash: str,
    prev_hash: str,
    recorded_at_utc: str,
    payload: dict[str, Any],
) -> str:
    canonical = json.dumps(
        {
            "seq_no": seq_no,
            "entry_id": entry_id,
            "event_kind": event_kind.value,
            "request_id": request_id,
            "experiment_id": experiment_id,
            "bucket_id": bucket_id,
            "decision": decision,
            "config_hash": config_hash,
            "prev_hash": prev_hash,
            "recorded_at_utc": recorded_at_utc,
            "payload": payload,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class CoworkAbLedgerService:
    """Maintains a tamper-evident SHA-256 hash chain of routing verdicts and breaker vouchers."""

    def __init__(self, initial_entries: list[LedgerEntry] | None = None) -> None:
        self._entries: list[LedgerEntry] = list(initial_entries or [])
        self._active_config_hash: str = ""
        self._summary_cache: dict[str, dict[str, Any]] = {}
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
            "cached_views": len(self._summary_cache),
            "entry_count": len(self._entries),
            "invalidation_count": self._invalidation_count,
        }

    def invalidate_for_config_hash(self, new_config_hash: str) -> int:
        cleared = len(self._summary_cache)
        self._summary_cache.clear()
        self._active_config_hash = new_config_hash
        self._invalidation_count += 1
        return cleared

    def load_entries(self, entries: list[LedgerEntry]) -> None:
        self._entries = sorted(entries, key=lambda e: e.seq_no)
        self._summary_cache.clear()

    def entries(self) -> list[LedgerEntry]:
        return list(self._entries)

    def tail_hash(self) -> str:
        return self._entries[-1].entry_hash if self._entries else GENESIS_HASH

    def append_record(
        self,
        event_kind: LedgerEventKind,
        request_id: str,
        experiment_id: str,
        bucket_id: int,
        decision: str,
        config_hash: str,
        payload: dict[str, Any] | None = None,
        recorded_at_utc: str | None = None,
    ) -> LedgerEntry:
        seq_no = (self._entries[-1].seq_no + 1) if self._entries else 1
        prev_hash = self.tail_hash()
        ts = recorded_at_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        safe_payload = dict(payload or {})
        entry_id = f"ldg-{seq_no:06d}-{hashlib.sha256(f'{seq_no}:{request_id}:{ts}'.encode('utf-8')).hexdigest()[:8]}"
        entry_hash = compute_entry_hash(
            seq_no=seq_no,
            entry_id=entry_id,
            event_kind=event_kind,
            request_id=request_id,
            experiment_id=experiment_id,
            bucket_id=bucket_id,
            decision=decision,
            config_hash=config_hash,
            prev_hash=prev_hash,
            recorded_at_utc=ts,
            payload=safe_payload,
        )
        entry = LedgerEntry(
            seq_no=seq_no,
            entry_id=entry_id,
            event_kind=event_kind,
            request_id=request_id,
            experiment_id=experiment_id,
            bucket_id=bucket_id,
            decision=decision,
            config_hash=config_hash,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
            recorded_at_utc=ts,
            payload=safe_payload,
        )
        self._entries.append(entry)
        self._active_config_hash = config_hash
        self._summary_cache.clear()
        return entry

    def verify_chain(self, entries: list[LedgerEntry] | None = None) -> LedgerVerifyReport:
        target = self._entries if entries is None else entries
        expected_prev = GENESIS_HASH
        for expected_seq, entry in enumerate(target, start=1):
            if entry.seq_no != expected_seq:
                return LedgerVerifyReport(
                    valid=False,
                    total_entries=len(target),
                    tail_hash=expected_prev,
                    broken_seq=entry.seq_no,
                    reason=f"SEQUENCE_GAP_EXPECTED_{expected_seq}",
                )
            if entry.prev_hash != expected_prev:
                return LedgerVerifyReport(
                    valid=False,
                    total_entries=len(target),
                    tail_hash=expected_prev,
                    broken_seq=entry.seq_no,
                    reason="PREV_HASH_MISMATCH",
                )
            recomputed = compute_entry_hash(
                seq_no=entry.seq_no,
                entry_id=entry.entry_id,
                event_kind=entry.event_kind,
                request_id=entry.request_id,
                experiment_id=entry.experiment_id,
                bucket_id=entry.bucket_id,
                decision=entry.decision,
                config_hash=entry.config_hash,
                prev_hash=entry.prev_hash,
                recorded_at_utc=entry.recorded_at_utc,
                payload=entry.payload,
            )
            if recomputed != entry.entry_hash:
                return LedgerVerifyReport(
                    valid=False,
                    total_entries=len(target),
                    tail_hash=expected_prev,
                    broken_seq=entry.seq_no,
                    reason="ENTRY_HASH_TAMPERED",
                )
            expected_prev = entry.entry_hash
        return LedgerVerifyReport(
            valid=True,
            total_entries=len(target),
            tail_hash=expected_prev,
            broken_seq=None,
            reason="CHAIN_INTACT",
        )

    def build_summary_view(self, config_hash: str) -> dict[str, Any]:
        if config_hash and config_hash == self._active_config_hash and config_hash in self._summary_cache:
            return dict(self._summary_cache[config_hash])
        counts_by_kind: dict[str, int] = {}
        counts_by_experiment: dict[str, int] = {}
        for entry in self._entries:
            counts_by_kind[entry.event_kind.value] = counts_by_kind.get(entry.event_kind.value, 0) + 1
            counts_by_experiment[entry.experiment_id] = counts_by_experiment.get(entry.experiment_id, 0) + 1
        verify = self.verify_chain()
        summary = {
            "config_hash": config_hash or self._active_config_hash,
            "entry_count": len(self._entries),
            "tail_hash": verify.tail_hash,
            "chain_valid": verify.valid,
            "counts_by_kind": counts_by_kind,
            "counts_by_experiment": counts_by_experiment,
        }
        if config_hash:
            self._active_config_hash = config_hash
            self._summary_cache[config_hash] = summary
        return dict(summary)

    def export_snapshot_atomic(self, target_path: str | Path, config_hash: str = "") -> LedgerExportReceipt:
        dest = Path(target_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        eff_hash = config_hash or self._active_config_hash
        verify = self.verify_chain()
        document = {
            "schema": "cowork_meet_ab.ledger_snapshot.v1",
            "config_hash": eff_hash,
            "chain_verification": verify.to_dict(),
            "summary": self.build_summary_view(eff_hash),
            "entries": [entry.to_dict() for entry in self._entries],
        }
        serialized = json.dumps(document, indent=2, ensure_ascii=False).encode("utf-8")

        tmp_name: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                prefix=f".{dest.name}.tmp.",
                dir=str(dest.parent),
                delete=False,
            ) as handle:
                tmp_name = handle.name
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, dest)
            tmp_name = None
        finally:
            if tmp_name is not None and os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

        return LedgerExportReceipt(
            target_path=str(dest),
            entry_count=len(self._entries),
            config_hash=eff_hash,
            tail_hash=verify.tail_hash,
            chain_valid=verify.valid,
            bytes_written=len(serialized),
        )
