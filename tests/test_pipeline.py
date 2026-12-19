"""End-to-end ingestion behaviour against a temp copy of the real SQLite database."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
import yaml

from cet_ingest.contract import ContractError
from cet_ingest.pipeline import CsvSchemaError, IngestReport, run_ingestion
from tests.conftest import SAMPLE_CONTRACT, SAMPLE_CSV


def _ingest(csv: Path, db: Path, contract: Path = SAMPLE_CONTRACT, **kw) -> IngestReport:
    return run_ingestion(csv, db, contract, **kw)


def _count(conn: sqlite3.Connection, table: str) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _reasons(conn: sqlite3.Connection) -> dict[str, list[str]]:
    return {
        row["record_key"]: json.loads(row["reasons"])
        for row in conn.execute("SELECT record_key, reasons FROM rejected_enrollments")
    }


@pytest.fixture
def custom_contract(tmp_path: Path):
    """Factory: copy the shipped contract, let the test edit the parsed YAML, write it back."""

    def _make(edit) -> Path:
        doc = yaml.safe_load(SAMPLE_CONTRACT.read_text(encoding="utf-8"))
        edit(doc)
        path = tmp_path / "custom.yml"
        path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
        return path

    return _make


# --- the provided sample file ---------------------------------------------------------


def test_sample_file_loads_valid_rows_and_quarantines_bad_dates(
    db_path: Path, conn: sqlite3.Connection
) -> None:
    report = _ingest(SAMPLE_CSV, db_path)

    assert (report.rows_read, report.rows_loaded, report.rows_rejected) == (34, 32, 2)
    assert _count(conn, "enrollments") == 32
    assert _reasons(conn) == {
        "21": ["course_date: '2023-02-29' is not a valid calendar date"],
        "26": [
            "course_date_plausible: course_date '1900-06-10' is before the "
            "plausibility floor 2000-01-01"
        ],
    }


def test_sample_dates_are_normalised_to_iso(db_path: Path, conn: sqlite3.Connection) -> None:
    _ingest(SAMPLE_CSV, db_path)
    dates = dict(conn.execute("SELECT enrollment_id, course_date FROM enrollments").fetchall())

    assert dates[1] == "2024-01-15"  # 15/01/2024
    assert dates[3] == "2024-01-20"  # 20 Jan 2024
    assert dates[5] == "2024-02-01"  # 01-02-2024 read day-first
    assert dates[6] == "2024-02-01"  # 2024/02/01
    assert dates[15] == "2024-04-01"  # 01-04-2024 read day-first


def test_sample_warnings(db_path: Path, conn: sqlite3.Connection) -> None:
    report = _ingest(SAMPLE_CSV, db_path)

    names = dict(conn.execute("SELECT enrollment_id, participant_name FROM enrollments"))
    assert names[19] == "Fiona W"  # loaded as submitted (ADR-0004)
    assert names[34] == "Charles Ng"

    by_rule = sorted((v.rule, key) for v, key in report.warnings)
    assert by_rule == [
        ("course_amount_consistent", "12"),
        ("course_amount_consistent", "23"),
        ("participant_name_consistent", "19"),
        ("participant_name_consistent", "34"),
    ]
    assert _count(conn, "ingestion_warnings") == 4


# --- the contract drives behaviour (extensibility) -------------------------------------


def test_severity_is_configured_in_the_contract(
    db_path: Path, conn: sqlite3.Connection, write_csv, custom_contract
) -> None:
    def downgrade_fee_rule(doc: dict) -> None:
        next(r for r in doc["quality"] if r["name"] == "fee_fully_accounted")["severity"] = (
            "warning"
        )

    csv = write_csv("1,P001,Alice Tan,1,2024-01-15,500,200,250")  # 200 + 250 != 500
    report = _ingest(csv, db_path, custom_contract(downgrade_fee_rule))

    assert report.rows_loaded == 1 and report.rows_rejected == 0
    assert [v.rule for v, _ in report.warnings] == ["fee_fully_accounted"]


def test_new_rule_needs_only_yaml(db_path: Path, write_csv, custom_contract) -> None:
    def add_id_format_rule(doc: dict) -> None:
        doc["quality"].append(
            {
                "name": "participant_id_format",
                "title": "Bad id format",
                "type": "row",
                "severity": "error",
                "check": "participant_id GLOB 'P[0-9][0-9][0-9]'",
                "message": "participant_id '{participant_id}' must look like P001",
            }
        )

    csv = write_csv(
        "1,P001,Alice Tan,1,2024-01-15,500,200,300",
        "2,X9,Bob Lee,1,2024-01-15,500,200,300",
    )
    report = _ingest(csv, db_path, custom_contract(add_id_format_rule))

    assert report.rows_loaded == 1
    assert report.rejected[0].reasons == [
        "participant_id_format: participant_id 'X9' must look like P001"
    ]


def test_param_override(db_path: Path, write_csv) -> None:
    csv = write_csv("1,P001,Alice Tan,1,2005-01-01,500,200,300")
    assert _ingest(csv, db_path).rows_rejected == 0
    report = _ingest(csv, db_path, param_overrides={"min_course_date": "2010-01-01"})
    assert report.rows_rejected == 1


def test_all_error_rules_are_reported_together(
    db_path: Path, conn: sqlite3.Connection, write_csv
) -> None:
    _ingest(write_csv("1,P001,Alice Tan,99,1999-01-01,500,200,250"), db_path)
    assert [r.split(":")[0] for r in _reasons(conn)["1"]] == [
        "course_date_plausible",
        "course_exists",
        "fee_fully_accounted",
    ]


def test_warnings_are_not_recorded_for_rejected_rows(db_path: Path, write_csv) -> None:
    # Row 3 is both a price outlier (warning) and fails the fee split (error).
    csv = write_csv(
        "1,P001,A,1,2024-01-15,500,200,300",
        "2,P002,B,1,2024-01-15,500,200,300",
        "3,P003,C,1,2024-01-15,750,200,300",
    )
    report = _ingest(csv, db_path)
    assert report.rows_rejected == 1
    assert report.warnings == []


def test_invalid_contract_fails_before_touching_the_db(
    db_path: Path, conn: sqlite3.Connection, custom_contract
) -> None:
    bad = custom_contract(lambda doc: doc["quality"][0].update(severity="fatal"))
    with pytest.raises(ContractError, match="severity"):
        _ingest(SAMPLE_CSV, db_path, bad)
    assert _count(conn, "enrollments") == 0


# --- operability: idempotency, resubmission, atomicity -------------------------------


def test_rerunning_same_file_is_idempotent(db_path: Path, conn: sqlite3.Connection) -> None:
    _ingest(SAMPLE_CSV, db_path)
    _ingest(SAMPLE_CSV, db_path)

    assert _count(conn, "enrollments") == 32
    assert _count(conn, "rejected_enrollments") == 2
    assert _count(conn, "ingestion_warnings") == 4


def test_corrected_resubmission_clears_previous_rejection(
    db_path: Path, conn: sqlite3.Connection, write_csv
) -> None:
    _ingest(write_csv("1,P001,Alice Tan,1,2023-02-29,500,200,300", name="cet_a.csv"), db_path)
    assert _count(conn, "rejected_enrollments") == 1

    _ingest(write_csv("1,P001,Alice Tan,1,2024-02-29,500,200,300", name="cet_a.csv"), db_path)
    assert _count(conn, "rejected_enrollments") == 0
    assert conn.execute("SELECT course_date FROM enrollments").fetchone()[0] == "2024-02-29"


def test_upsert_updates_existing_enrollment(
    db_path: Path, conn: sqlite3.Connection, write_csv
) -> None:
    _ingest(write_csv("1,P001,Alice Tan,1,2024-01-15,500,200,300"), db_path)
    _ingest(write_csv("1,P001,Alice Tan,1,2024-01-15,500,250,250"), db_path)

    row = conn.execute("SELECT subsidy, credits_used FROM enrollments").fetchone()
    assert tuple(row) == (250.0, 250.0)
    assert _count(conn, "enrollments") == 1


def test_parse_errors_capture_all_fields_and_raw_values(
    db_path: Path, conn: sqlite3.Connection, write_csv
) -> None:
    report = _ingest(write_csv("abc,P001,Alice Tan,1,not-a-date,500,200,300"), db_path)

    assert report.rows_rejected == 1
    row = conn.execute(
        "SELECT record_key, raw_record, reasons FROM rejected_enrollments"
    ).fetchone()
    assert row["record_key"] == "abc"
    assert json.loads(row["raw_record"])["course_date"] == "not-a-date"
    assert json.loads(row["reasons"]) == [
        "enrollment_id: 'abc' is not an integer",
        "course_date: 'not-a-date' does not match any accepted date format",
    ]


def test_outdated_audit_table_is_recreated(db_path: Path, conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE ingestion_warnings (source_file TEXT, check_name TEXT)")
    conn.commit()
    _ingest(SAMPLE_CSV, db_path)
    assert _count(conn, "ingestion_warnings") == 4


@pytest.mark.parametrize(
    "header",
    [
        "enrollment_id,participant_id,participant_name,course_id,course_date,amount,subsidy",
        "enrollment_id,participant_id,participant_name,course_id,course_date,amount,subsidy,"
        "credits_used,unexpected",
    ],
)
def test_header_mismatch_fails_whole_batch_and_writes_nothing(
    db_path: Path, conn: sqlite3.Connection, write_csv, header: str
) -> None:
    path = write_csv("1,P001,Alice Tan,1,2024-01-15,500,200,300", header=header)
    with pytest.raises(CsvSchemaError):
        _ingest(path, db_path)
    assert _count(conn, "enrollments") == 0


def test_missing_target_table_is_a_clear_error(tmp_path: Path, write_csv) -> None:
    empty_db = tmp_path / "empty.db"
    sqlite3.connect(empty_db).close()
    with pytest.raises(RuntimeError, match="enrollments"):
        _ingest(write_csv("1,P001,Alice Tan,1,2024-01-15,500,200,300"), empty_db)


def test_missing_db_file_is_not_created(tmp_path: Path, write_csv) -> None:
    missing = tmp_path / "typo.db"
    with pytest.raises(RuntimeError, match="not found"):
        _ingest(write_csv("1,P001,Alice Tan,1,2024-01-15,500,200,300"), missing)
    assert not missing.exists()


# --- review round: malformed rows, stale versions, id reuse ------------------------------


def test_row_with_extra_fields_is_rejected(
    db_path: Path, conn: sqlite3.Connection, write_csv
) -> None:
    report = _ingest(write_csv("1,P001,Alice Tan,1,2024-01-15,500,200,300,EXTRA"), db_path)
    assert report.rows_loaded == 0
    assert _reasons(conn)["1"] == ["row: has 9 fields, header has 8"]


def test_rejected_resubmission_keeps_last_good_version_and_warns(
    db_path: Path, conn: sqlite3.Connection, write_csv
) -> None:
    _ingest(write_csv("2,P002,Bob Lee,1,2024-01-15,500,200,300", name="cet.csv"), db_path)
    report = _ingest(write_csv("2,P002,Bob Lee,1,2023-02-29,500,200,300", name="cet.csv"), db_path)

    assert report.rows_rejected == 1
    # The earlier valid version is kept, and the reviewer is told so.
    assert conn.execute("SELECT course_date FROM enrollments").fetchone()[0] == "2024-01-15"
    [(warning, key)] = report.warnings
    assert (warning.rule, key) == ("previous_version_kept", "2")
    assert "earlier loaded version" in warning.message
    assert _count(conn, "ingestion_warnings") == 1


def test_enrollment_id_reused_for_another_participant_is_rejected(
    db_path: Path, conn: sqlite3.Connection, write_csv
) -> None:
    _ingest(write_csv("9,P009,Irene Chua,1,2024-01-15,500,200,300", name="a.csv"), db_path)
    report = _ingest(write_csv("9,P777,Someone,2,2024-02-15,600,300,300", name="b.csv"), db_path)

    assert report.rows_rejected == 1
    assert _reasons(conn)["9"] == [
        "existing_identity_unchanged: enrollment_id 9 already belongs to participant P009 "
        "(course 1); refusing to overwrite with participant P777 (course 2)"
    ]
    rows = [tuple(r) for r in conn.execute("SELECT participant_id, course_id FROM enrollments")]
    assert rows == [("P009", 1)]  # the original enrolment is untouched


def test_corrections_to_the_same_identity_still_upsert(
    db_path: Path, conn: sqlite3.Connection, write_csv
) -> None:
    _ingest(write_csv("9,P009,Irene Chua,1,2024-01-15,500,200,300"), db_path)
    report = _ingest(write_csv("9,P009,Irene Chua,1,2024-01-20,500,250,250"), db_path)
    assert report.rows_rejected == 0
    assert conn.execute("SELECT course_date FROM enrollments").fetchone()[0] == "2024-01-20"
