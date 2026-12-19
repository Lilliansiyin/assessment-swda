"""The ingestion_logs audit log: one append-only row per run, including failed runs."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from cet_ingest.contract import ContractError
from cet_ingest.pipeline import CsvSchemaError, run_ingestion
from tests.conftest import SAMPLE_CONTRACT, SAMPLE_CSV


def _runs(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM ingestion_logs ORDER BY started_at, rowid").fetchall()


def test_successful_run_is_logged(db_path: Path, conn: sqlite3.Connection) -> None:
    report = run_ingestion(SAMPLE_CSV, db_path, SAMPLE_CONTRACT)

    [run] = _runs(conn)
    assert run["run_id"] == report.run_id
    assert run["status"] == "success"
    assert run["source_file"] == "enrolments.csv"
    assert run["file_sha256"] == hashlib.sha256(SAMPLE_CSV.read_bytes()).hexdigest()
    assert (run["contract_id"], run["contract_version"]) == ("cet-enrolments", "1.1.0")
    assert json.loads(run["params"]) == {"min_course_date": "2000-01-01", "amount_tolerance": 0.005}
    assert (run["rows_read"], run["rows_loaded"], run["rows_rejected"], run["warnings"]) == (
        34,
        32,
        2,
        4,
    )
    assert run["started_at"] <= run["finished_at"]
    assert run["error"] is None


def test_runs_are_appended_and_audit_rows_link_to_latest_run(
    db_path: Path, conn: sqlite3.Connection
) -> None:
    run_ingestion(SAMPLE_CSV, db_path, SAMPLE_CONTRACT)
    second = run_ingestion(SAMPLE_CSV, db_path, SAMPLE_CONTRACT)

    assert len(_runs(conn)) == 2  # append-only history
    assert conn.execute("SELECT count(*) FROM enrollments").fetchone()[0] == 32  # idempotent data
    for table in ("rejected_enrollments", "ingestion_warnings"):
        run_ids = {r[0] for r in conn.execute(f"SELECT DISTINCT run_id FROM {table}")}
        assert run_ids == {second.run_id}


def test_failed_run_is_logged_with_error_and_nothing_else_written(
    db_path: Path, conn: sqlite3.Connection, write_csv
) -> None:
    bad = write_csv("1,2,3", header="a,b,c")
    with pytest.raises(CsvSchemaError):
        run_ingestion(bad, db_path, SAMPLE_CONTRACT)

    [run] = _runs(conn)
    assert run["status"] == "failed"
    assert "header mismatch" in run["error"]
    assert run["contract_id"] == "cet-enrolments"
    assert run["rows_loaded"] is None
    assert conn.execute("SELECT count(*) FROM enrollments").fetchone()[0] == 0


def test_invalid_contract_failure_is_logged(
    db_path: Path, conn: sqlite3.Connection, tmp_path: Path
) -> None:
    bad_contract = tmp_path / "bad.yml"
    bad_contract.write_text("kind: DataContract\n", encoding="utf-8")
    with pytest.raises(ContractError):
        run_ingestion(SAMPLE_CSV, db_path, bad_contract)

    [run] = _runs(conn)
    assert run["status"] == "failed"
    assert run["contract_id"] is None
    assert "invalid contract" in run["error"]


def test_outdated_run_log_is_never_dropped(db_path: Path, conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE ingestion_logs (run_id TEXT, note TEXT)")
    conn.execute("INSERT INTO ingestion_logs VALUES ('old', 'history')")
    conn.commit()

    with pytest.raises(RuntimeError, match="never dropped"):
        run_ingestion(SAMPLE_CSV, db_path, SAMPLE_CONTRACT)
    # The original error surfaces, the history row survives, and no data was loaded.
    assert [tuple(r) for r in conn.execute("SELECT note FROM ingestion_logs")] == [("history",)]
    assert conn.execute("SELECT count(*) FROM enrollments").fetchone()[0] == 0
