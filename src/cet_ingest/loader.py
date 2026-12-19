"""SQLite persistence for one ingestion run, driven by the contract's ``target``.

Everything for a single source file is written in **one transaction**, so a crash halfway
leaves the database exactly as it was (all-or-nothing per file).

Idempotency strategy (ADR-0003):
* target table              -> UPSERT on ``target.key``.
* ``rejected_<target>``     -> replace all rows for the same ``source_file``.
* ``ingestion_warnings``    -> replace all rows for the same ``source_file``.
So re-running a file, or resubmitting a corrected version under the same name, converges
to the same state instead of accumulating duplicates.

Audit trail:
* ``ingestion_logs``        -> APPEND-ONLY, one row per run (success or failure). The two
  tables above carry the ``run_id`` of the run that produced their rows.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cet_ingest.contract import Contract
from cet_ingest.rules import Violation

logger = logging.getLogger(__name__)

WARNINGS_TABLE = "ingestion_warnings"
LOGS_TABLE = "ingestion_logs"


@dataclass
class RunRecord:
    """One row of the ingestion_logs audit log, filled in as the run progresses."""

    run_id: str
    source_file: str
    started_at: str
    file_sha256: str | None = None
    contract_id: str | None = None
    contract_version: str | None = None
    params: dict[str, Any] | None = None
    status: str = "running"  # -> "success" | "failed"
    rows_read: int | None = None
    rows_loaded: int | None = None
    rows_rejected: int | None = None
    warnings: int | None = None
    finished_at: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class RejectedRow:
    """A CSV row that will not be loaded, and every reason why."""

    source_line: int
    record_key: str | None  # raw key value(s), may not even be valid
    raw: dict[str, Any]
    reasons: list[str]


def rejected_table(contract: Contract) -> str:
    return f"rejected_{contract.target.table}"


# Audit table layouts, declared once: used to build the DDL *and* to detect outdated tables.
_REJECTED_COLUMNS: tuple[tuple[str, str], ...] = (
    ("source_file", "TEXT NOT NULL"),
    ("source_line", "INTEGER NOT NULL"),  # 1-based CSV line (line 1 = header)
    ("record_key", "TEXT"),  # raw target-key value as submitted
    ("raw_record", "TEXT NOT NULL"),  # JSON: the row exactly as submitted
    ("reasons", "TEXT NOT NULL"),  # JSON array: "<field|rule>: <message>"
    ("run_id", "TEXT NOT NULL"),  # -> ingestion_logs.run_id
)
_WARNING_COLUMNS: tuple[tuple[str, str], ...] = (
    ("source_file", "TEXT NOT NULL"),
    ("source_line", "INTEGER NOT NULL"),
    ("record_key", "TEXT"),
    ("rule", "TEXT NOT NULL"),  # contract quality rule name
    ("message", "TEXT NOT NULL"),
    ("run_id", "TEXT NOT NULL"),  # -> ingestion_logs.run_id
)
_RUN_COLUMNS: tuple[tuple[str, str], ...] = (
    ("run_id", "TEXT PRIMARY KEY"),  # uuid4 hex
    ("source_file", "TEXT NOT NULL"),
    ("file_sha256", "TEXT"),  # identifies the exact file content that was processed
    ("contract_id", "TEXT"),  # NULL when the contract itself could not be loaded
    ("contract_version", "TEXT"),
    ("params", "TEXT"),  # JSON: effective params (contract defaults + overrides)
    ("status", "TEXT NOT NULL"),  # success | failed
    ("rows_read", "INTEGER"),
    ("rows_loaded", "INTEGER"),
    ("rows_rejected", "INTEGER"),
    ("warnings", "INTEGER"),
    ("started_at", "TEXT NOT NULL"),  # ISO-8601 UTC
    ("finished_at", "TEXT"),
    ("error", "TEXT"),  # failure message for status = failed
)


def _audit_tables(contract: Contract) -> dict[str, tuple[tuple[tuple[str, str], ...], str]]:
    """table -> (columns, extra constraint clause)."""
    return {
        rejected_table(contract): (_REJECTED_COLUMNS, ", PRIMARY KEY (source_file, source_line)"),
        WARNINGS_TABLE: (_WARNING_COLUMNS, ""),
    }


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def assert_target_table(conn: sqlite3.Connection, contract: Contract) -> None:
    """The domain table is owned by the platform schema; we never create it implicitly."""
    table = contract.target.table
    existing = _columns(conn, table)
    if not existing:
        raise RuntimeError(f"Target table '{table}' not found. Is this the correct database file?")
    if missing := [c for c in contract.field_names if c not in existing]:
        raise RuntimeError(f"Target table '{table}' lacks contract column(s) {missing}")


def _ensure_table(
    conn: sqlite3.Connection,
    table: str,
    columns: tuple[tuple[str, str], ...],
    constraint: str = "",
    *,
    recreate_if_outdated: bool,
) -> None:
    existing = _columns(conn, table)
    if existing and existing != [name for name, _ in columns]:
        if not recreate_if_outdated:
            raise RuntimeError(
                f"Table '{table}' has an outdated layout {existing}; it holds history, so "
                "it is never dropped automatically. Migrate it explicitly."
            )
        logger.warning("Recreating audit table %s (layout changed)", table)
        conn.execute(f"DROP TABLE {table}")
        existing = []
    if not existing:
        body = ", ".join(f"{name} {sql_type}" for name, sql_type in columns)
        conn.execute(f"CREATE TABLE {table} ({body}{constraint})")


def find_existing(conn: sqlite3.Connection, contract: Contract, raw: Mapping[str, Any]) -> bool:
    """Is a row with this (raw, as-submitted) target key already loaded?

    Compared as text, so it also works when the submitted key failed to parse.
    """
    key = contract.target.key
    values = [str(raw.get(k) or "").strip() for k in key]
    if not all(values):
        return False
    where = " AND ".join(f'CAST("{k}" AS TEXT) = ?' for k in key)
    sql = f'SELECT 1 FROM "{contract.target.table}" WHERE {where} LIMIT 1'
    return conn.execute(sql, values).fetchone() is not None


def ensure_audit_tables(conn: sqlite3.Connection, contract: Contract) -> None:
    """Create the per-file audit tables; recreate any whose layout is outdated.

    Their rows are derived data (re-running the source files rebuilds them), so
    recreating an outdated table is safe and avoids a migration framework.
    """
    for table, (columns, constraint) in _audit_tables(contract).items():
        _ensure_table(conn, table, columns, constraint, recreate_if_outdated=True)


def ensure_logs_table(conn: sqlite3.Connection) -> None:
    """Create the append-only run log. Never dropped: it is the history itself."""
    _ensure_table(conn, LOGS_TABLE, _RUN_COLUMNS, recreate_if_outdated=False)


def insert_run(conn: sqlite3.Connection, run: RunRecord) -> None:
    values = {**run.__dict__, "params": json.dumps(run.params) if run.params else None}
    names = [name for name, _ in _RUN_COLUMNS]
    conn.execute(
        f"INSERT INTO {LOGS_TABLE} ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})",
        [values[n] for n in names],
    )


def log_failed_run(db_path: Path, run: RunRecord) -> None:
    """Record a failed run in its own transaction (the data transaction was rolled back)."""
    with closing(sqlite3.connect(db_path)) as conn, conn:
        ensure_logs_table(conn)
        insert_run(conn, run)


def _upsert_sql(contract: Contract) -> str:
    cols = contract.field_names
    key = contract.target.key
    updates = ", ".join(f'"{c}" = excluded."{c}"' for c in cols if c not in key)
    return (
        f'INSERT INTO "{contract.target.table}" ({", ".join(f'"{c}"' for c in cols)}) '
        f"VALUES ({', '.join('?' for _ in cols)}) "
        f"ON CONFLICT ({', '.join(f'"{k}"' for k in key)}) DO UPDATE SET {updates}"
    )


def write_run(
    conn: sqlite3.Connection,
    contract: Contract,
    *,
    run: RunRecord,
    accepted: Sequence[Mapping[str, Any]],
    rejected: Sequence[RejectedRow],
    warnings: Sequence[tuple[Violation, str | None]],
) -> None:
    """Persist one run atomically: data, audit rows and the run-log row commit together."""
    source_file = run.source_file
    with conn:  # BEGIN ... COMMIT, or ROLLBACK on exception
        ensure_audit_tables(conn, contract)
        ensure_logs_table(conn)
        conn.executemany(
            _upsert_sql(contract),
            [tuple(row[c] for c in contract.field_names) for row in accepted],
        )

        rej = rejected_table(contract)
        conn.execute(f"DELETE FROM {rej} WHERE source_file = ?", (source_file,))
        conn.executemany(
            f"INSERT INTO {rej} VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    source_file,
                    r.source_line,
                    r.record_key,
                    json.dumps(r.raw),
                    json.dumps(r.reasons),
                    run.run_id,
                )
                for r in rejected
            ],
        )

        conn.execute(f"DELETE FROM {WARNINGS_TABLE} WHERE source_file = ?", (source_file,))
        conn.executemany(
            f"INSERT INTO {WARNINGS_TABLE} VALUES (?, ?, ?, ?, ?, ?)",
            [(source_file, v.line, key, v.rule, v.message, run.run_id) for v, key in warnings],
        )
        insert_run(conn, run)
