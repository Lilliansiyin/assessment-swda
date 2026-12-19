"""Orchestrates one ingestion run, entirely driven by the YAML data contract.

Every run, successful or failed, is logged in ``ingestion_logs``.

CSV ─► header == contract.schema ─► coerce (schema) ─► temp.staging ─► SQL rules ─► load
          │ fail-fast                 │ reject           (quality)     │ error  │ warning
          ▼                           ▼                                 ▼        ▼
    CsvSchemaError           rejected_<target>             rejected_<target>  ingestion_warnings
"""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import sqlite3
import uuid
from collections import defaultdict
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cet_ingest.coercion import coerce_row
from cet_ingest.contract import Contract, load_contract
from cet_ingest.loader import (
    RejectedRow,
    RunRecord,
    assert_target_table,
    find_existing,
    log_failed_run,
    write_run,
)
from cet_ingest.rules import StagedRow, Violation, evaluate_rules, resolve_params, stage_rows

logger = logging.getLogger(__name__)


class CsvSchemaError(ValueError):
    """The file's header does not match the contract; nothing is loaded."""


@dataclass
class IngestReport:
    source_file: str
    target_table: str
    key_name: str
    run_id: str
    rows_read: int = 0
    rows_loaded: int = 0
    rejected: list[RejectedRow] = field(default_factory=list)
    warnings: list[tuple[Violation, str | None]] = field(default_factory=list)

    @property
    def rows_rejected(self) -> int:
        return len(self.rejected)


def _record_key(raw: Mapping[str, Any], contract: Contract) -> str | None:
    """The target key as submitted: plain value for a single key, JSON for a composite."""
    key = contract.target.key
    if len(key) == 1:
        return raw.get(key[0])
    return json.dumps({k: raw.get(k) for k in key})


def _read_csv(csv_path: Path, contract: Contract) -> list[tuple[int, dict[str, str]]]:
    with csv_path.open(newline="", encoding=contract.source.encoding) as fh:
        reader = csv.DictReader(fh)
        header = [h.strip() for h in (reader.fieldnames or [])]
        expected = set(contract.field_names)
        if set(header) != expected:
            missing, extra = sorted(expected - set(header)), sorted(set(header) - expected)
            raise CsvSchemaError(
                f"{csv_path.name}: header mismatch with contract '{contract.id}'; "
                f"missing={missing} extra={extra}"
            )
        reader.fieldnames = header
        # line_num is the physical CSV line, so ops can open the file and find the row.
        return [(reader.line_num, dict(row)) for row in reader]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def run_ingestion(
    csv_path: Path | str,
    db_path: Path | str,
    contract: Contract | Path | str,
    *,
    param_overrides: Mapping[str, str] | None = None,
) -> IngestReport:
    """Ingest one CSV into the SQLite database at ``db_path`` according to ``contract``.

    Every run is recorded in ``ingestion_logs``: successful runs in the same transaction
    as their data, failed runs in a separate transaction after the rollback (as long as
    the database file exists), and then the original exception is re-raised.
    """
    csv_path, db_path = Path(csv_path), Path(db_path)
    run = RunRecord(run_id=uuid.uuid4().hex, source_file=csv_path.name, started_at=_now())
    try:
        return _ingest(csv_path, db_path, contract, run, param_overrides or {})
    except Exception as exc:
        run.status, run.finished_at, run.error = "failed", _now(), str(exc)
        if db_path.is_file():  # nowhere to log if the database itself is missing
            try:
                log_failed_run(db_path, run)
            except Exception as log_exc:  # never let logging mask the original error
                logger.warning("Could not record failed run %s: %s", run.run_id, log_exc)
        raise


def _ingest(
    csv_path: Path,
    db_path: Path,
    contract: Contract | Path | str,
    run: RunRecord,
    param_overrides: Mapping[str, str],
) -> IngestReport:
    if not isinstance(contract, Contract):
        contract = load_contract(contract)
    run.contract_id, run.contract_version = contract.id, contract.version
    params = resolve_params(contract, param_overrides)
    run.params = params
    if csv_path.is_file():
        run.file_sha256 = hashlib.sha256(csv_path.read_bytes()).hexdigest()

    report = IngestReport(
        source_file=csv_path.name,
        target_table=contract.target.table,
        key_name=", ".join(contract.target.key),
        run_id=run.run_id,
    )

    if not db_path.is_file():
        # sqlite3.connect would silently create an empty DB for a mistyped path.
        raise RuntimeError(f"database file not found: {db_path}")
    with closing(sqlite3.connect(db_path)) as conn:
        assert_target_table(conn, contract)  # wrong --db fails before any work
        raw_rows = _read_csv(csv_path, contract)
        report.rows_read = len(raw_rows)

        # 1. Schema: parse every row; unparseable rows are rejected with all field errors.
        staged: list[StagedRow] = []
        raw_by_line: dict[int, dict[str, str]] = {}
        for line, raw in raw_rows:
            raw_by_line[line] = raw
            values, errors = coerce_row(raw, contract.schema_)
            if extra := raw.pop(None, None):  # csv puts surplus fields under the None key
                n_header = len(contract.field_names)
                errors.insert(0, f"row: has {n_header + len(extra)} fields, header has {n_header}")
                raw["_extra_fields"] = extra
            if errors:
                report.rejected.append(RejectedRow(line, _record_key(raw, contract), raw, errors))
            else:
                staged.append(StagedRow(line, values))

        # 2. Quality: every SQL rule over the parsed rows.
        stage_rows(conn, contract, staged)
        violations = evaluate_rules(conn, contract, params)

        error_reasons: dict[int, list[str]] = defaultdict(list)
        for v in violations:
            if v.severity == "error":
                error_reasons[v.line].append(f"{v.rule}: {v.message}")
        for line, reasons in error_reasons.items():
            raw = raw_by_line[line]
            report.rejected.append(RejectedRow(line, _record_key(raw, contract), raw, reasons))
        report.rejected.sort(key=lambda r: r.source_line)

        # Warnings only matter for rows that are actually loaded...
        report.warnings = [
            (v, _record_key(raw_by_line[v.line], contract))
            for v in violations
            if v.severity == "warning" and v.line not in error_reasons
        ]
        # ...plus one engine-level warning: a rejected row whose earlier version is still
        # loaded. We keep the last good version (never lose valid data to a bad
        # resubmission) but must say so, because the target is now older than the file.
        for rej in report.rejected:
            if find_existing(conn, contract, raw_by_line[rej.source_line]):
                stale = Violation(
                    rule="previous_version_kept",
                    title="Old version kept",
                    severity="warning",
                    line=rej.source_line,
                    message=(
                        f"row rejected; the earlier loaded version of {report.key_name} "
                        f"{rej.record_key} remains in {contract.target.table}"
                    ),
                )
                report.warnings.append((stale, rej.record_key))
        report.warnings.sort(key=lambda w: w[0].line)
        accepted = [r.values for r in staged if r.line not in error_reasons]
        report.rows_loaded = len(accepted)

        # 3. Load: one transaction for target + audit tables + run-log row.
        run.status, run.finished_at = "success", _now()
        run.rows_read, run.rows_loaded = report.rows_read, report.rows_loaded
        run.rows_rejected, run.warnings = report.rows_rejected, len(report.warnings)
        write_run(
            conn,
            contract,
            run=run,
            accepted=accepted,
            rejected=report.rejected,
            warnings=report.warnings,
        )

    logger.info(
        "Run %s: ingested %s with contract %s@%s: read=%d loaded=%d rejected=%d warnings=%d",
        run.run_id,
        report.source_file,
        contract.id,
        contract.version,
        report.rows_read,
        report.rows_loaded,
        report.rows_rejected,
        len(report.warnings),
    )
    return report
