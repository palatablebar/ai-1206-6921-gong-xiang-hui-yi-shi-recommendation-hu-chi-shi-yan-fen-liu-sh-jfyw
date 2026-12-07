from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

GENESIS_HASH = "0" * 64


class LedgerEventKind(str, Enum):
    ROUTE_ASSIGNMENT = "ROUTE_ASSIGNMENT"
    OOD_ISOLATION = "OOD_ISOLATION"
    POLICY_PUBLISH = "POLICY_PUBLISH"
    BREAKER_ROLLBACK = "BREAKER_ROLLBACK"
    CACHE_INVALIDATION = "CACHE_INVALIDATION"


@dataclass(frozen=True)
class LedgerEntry:
    seq_no: int
    entry_id: str
    event_kind: LedgerEventKind
    request_id: str
    experiment_id: str
    bucket_id: int
    decision: str
    config_hash: str
    prev_hash: str
    entry_hash: str
    recorded_at_utc: str
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq_no": self.seq_no,
            "entry_id": self.entry_id,
            "event_kind": self.event_kind.value,
            "request_id": self.request_id,
            "experiment_id": self.experiment_id,
            "bucket_id": self.bucket_id,
            "decision": self.decision,
            "config_hash": self.config_hash,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "recorded_at_utc": self.recorded_at_utc,
            "payload": self.payload,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> LedgerEntry:
        kind = raw["event_kind"]
        event_kind = kind if isinstance(kind, LedgerEventKind) else LedgerEventKind(str(kind))
        return cls(
            seq_no=int(raw["seq_no"]),
            entry_id=str(raw["entry_id"]),
            event_kind=event_kind,
            request_id=str(raw["request_id"]),
            experiment_id=str(raw["experiment_id"]),
            bucket_id=int(raw["bucket_id"]),
            decision=str(raw["decision"]),
            config_hash=str(raw["config_hash"]),
            prev_hash=str(raw["prev_hash"]),
            entry_hash=str(raw["entry_hash"]),
            recorded_at_utc=str(raw["recorded_at_utc"]),
            payload=dict(raw.get("payload") or {}),
        )


@dataclass(frozen=True)
class LedgerVerifyReport:
    valid: bool
    total_entries: int
    tail_hash: str
    broken_seq: int | None = None
    reason: str = "CHAIN_INTACT"

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "total_entries": self.total_entries,
            "tail_hash": self.tail_hash,
            "broken_seq": self.broken_seq,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class LedgerExportReceipt:
    target_path: str
    entry_count: int
    config_hash: str
    tail_hash: str
    chain_valid: bool
    bytes_written: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_path": self.target_path,
            "entry_count": self.entry_count,
            "config_hash": self.config_hash,
            "tail_hash": self.tail_hash,
            "chain_valid": self.chain_valid,
            "bytes_written": self.bytes_written,
        }
