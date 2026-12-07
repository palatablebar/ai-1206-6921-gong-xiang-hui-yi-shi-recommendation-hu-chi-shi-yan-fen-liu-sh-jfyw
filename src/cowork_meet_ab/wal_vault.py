from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


class WalOptimisticConflictError(RuntimeError):
    """Raised when a SQLite WAL BEGIN IMMEDIATE write detects a stale expected_version."""

    def __init__(self, expected_version: int, actual_version: int) -> None:
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"stale revision conflict: expected_version={expected_version}, actual_version={actual_version}"
        )


class WalVault:
    """SQLite WAL persistence store for experiment revisions, breaker states, cache epochs, and ledger entries."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self, isolation_level: str | None = None) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=isolation_level)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS registry_head (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    active_version INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    updated_at_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS exp_revisions (
                    version_id INTEGER PRIMARY KEY,
                    config_hash TEXT NOT NULL,
                    policy_json TEXT NOT NULL,
                    layers_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    source_version INTEGER,
                    created_at_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS cache_epochs (
                    subsystem_name TEXT PRIMARY KEY,
                    config_hash TEXT NOT NULL,
                    version_id INTEGER NOT NULL,
                    invalidated_at_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS breaker_states (
                    experiment_id TEXT PRIMARY KEY,
                    layer_id TEXT NOT NULL,
                    state TEXT NOT NULL,
                    trip_reason TEXT NOT NULL,
                    noshow_rate REAL NOT NULL,
                    overtime_rate REAL NOT NULL,
                    config_hash TEXT NOT NULL,
                    updated_at_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS ab_ledger_records (
                    seq_no INTEGER PRIMARY KEY,
                    entry_id TEXT NOT NULL UNIQUE,
                    event_kind TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    experiment_id TEXT NOT NULL,
                    bucket_id INTEGER NOT NULL,
                    decision TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    recorded_at_utc TEXT NOT NULL
                );
                """
            )
            conn.commit()

    def get_active_revision_row(self) -> dict[str, Any] | None:
        with self._connect() as conn:
            head = conn.execute("SELECT active_version, config_hash FROM registry_head WHERE id = 1").fetchone()
            if head is None:
                return None
            row = conn.execute(
                "SELECT * FROM exp_revisions WHERE version_id = ?",
                (int(head["active_version"]),),
            ).fetchone()
            return dict(row) if row is not None else None

    def get_revision_row(self, version_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM exp_revisions WHERE version_id = ?", (version_id,)).fetchone()
            return dict(row) if row is not None else None

    def list_revision_rows(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM exp_revisions ORDER BY version_id ASC").fetchall()
            return [dict(r) for r in rows]

    def commit_revision_optimistic(
        self,
        expected_version: int,
        config_hash: str,
        policy_json: str,
        layers_json: str,
        status: str,
        actor: str,
        reason: str,
        subsystems: tuple[str, ...],
        source_version: int | None = None,
    ) -> dict[str, Any]:
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._connect(isolation_level=None) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                head = conn.execute("SELECT active_version FROM registry_head WHERE id = 1").fetchone()
                current_version = int(head["active_version"]) if head is not None else 0
                if expected_version != current_version:
                    conn.execute("ROLLBACK")
                    raise WalOptimisticConflictError(expected_version=expected_version, actual_version=current_version)

                max_row = conn.execute("SELECT COALESCE(MAX(version_id), 0) AS max_ver FROM exp_revisions").fetchone()
                next_version = int(max_row["max_ver"]) + 1
                conn.execute(
                    """
                    INSERT INTO exp_revisions (
                        version_id, config_hash, policy_json, layers_json,
                        status, actor, reason, source_version, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (next_version, config_hash, policy_json, layers_json, status, actor, reason, source_version, ts),
                )
                conn.execute(
                    """
                    INSERT INTO registry_head (id, active_version, config_hash, updated_at_utc)
                    VALUES (1, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        active_version = excluded.active_version,
                        config_hash = excluded.config_hash,
                        updated_at_utc = excluded.updated_at_utc
                    """,
                    (next_version, config_hash, ts),
                )
                for subsystem in subsystems:
                    conn.execute(
                        """
                        INSERT INTO cache_epochs (subsystem_name, config_hash, version_id, invalidated_at_utc)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(subsystem_name) DO UPDATE SET
                            config_hash = excluded.config_hash,
                            version_id = excluded.version_id,
                            invalidated_at_utc = excluded.invalidated_at_utc
                        """,
                        (subsystem, config_hash, next_version, ts),
                    )
                conn.execute("COMMIT")
            except Exception:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

        row = self.get_revision_row(next_version)
        assert row is not None
        return row

    def list_cache_epochs(self) -> dict[str, dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM cache_epochs ORDER BY subsystem_name ASC").fetchall()
            return {str(r["subsystem_name"]): dict(r) for r in rows}

    def save_breaker_state(
        self,
        experiment_id: str,
        layer_id: str,
        state: str,
        trip_reason: str,
        noshow_rate: float,
        overtime_rate: float,
        config_hash: str,
    ) -> None:
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO breaker_states (
                    experiment_id, layer_id, state, trip_reason,
                    noshow_rate, overtime_rate, config_hash, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(experiment_id) DO UPDATE SET
                    layer_id = excluded.layer_id,
                    state = excluded.state,
                    trip_reason = excluded.trip_reason,
                    noshow_rate = excluded.noshow_rate,
                    overtime_rate = excluded.overtime_rate,
                    config_hash = excluded.config_hash,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (experiment_id, layer_id, state, trip_reason, noshow_rate, overtime_rate, config_hash, ts),
            )
            conn.commit()

    def list_breaker_states(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM breaker_states ORDER BY experiment_id ASC").fetchall()
            return [dict(r) for r in rows]

    def append_ledger_row(self, entry_dict: dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO ab_ledger_records (
                    seq_no, entry_id, event_kind, request_id, experiment_id,
                    bucket_id, decision, config_hash, prev_hash, entry_hash,
                    payload_json, recorded_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(entry_dict["seq_no"]),
                    str(entry_dict["entry_id"]),
                    str(entry_dict["event_kind"]),
                    str(entry_dict["request_id"]),
                    str(entry_dict["experiment_id"]),
                    int(entry_dict["bucket_id"]),
                    str(entry_dict["decision"]),
                    str(entry_dict["config_hash"]),
                    str(entry_dict["prev_hash"]),
                    str(entry_dict["entry_hash"]),
                    json.dumps(entry_dict.get("payload") or {}, ensure_ascii=False, sort_keys=True),
                    str(entry_dict["recorded_at_utc"]),
                ),
            )
            conn.commit()

    def load_ledger_rows(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM ab_ledger_records ORDER BY seq_no ASC").fetchall()
            result: list[dict[str, Any]] = []
            for r in rows:
                item = dict(r)
                item["payload"] = json.loads(item.pop("payload_json"))
                result.append(item)
            return result
