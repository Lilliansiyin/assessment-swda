"""Section 3: participants who registered for a course without meeting its prerequisites.

Rule (ADR-0005): prerequisite P of course C is met for an enrolment E only if the same
participant has an enrolment in P with course_date strictly earlier than E.course_date.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from cet_ingest.pipeline import run_ingestion
from tests.conftest import REPO_ROOT, SAMPLE_CONTRACT, SAMPLE_CSV

REPORT_SQL = (REPO_ROOT / "sql" / "prerequisite_violations.sql").read_text()


def _run_report(conn: sqlite3.Connection) -> dict[int, list[int]]:
    """enrollment_id -> missing prerequisite course ids."""
    conn.row_factory = sqlite3.Row
    return {
        row["enrollment_id"]: json.loads(row["missing_prerequisite_ids"])
        for row in conn.execute(REPORT_SQL)
    }


@pytest.fixture
def mem_conn() -> Iterator[sqlite3.Connection]:
    """Minimal in-memory schema with a small prerequisite chain: 3 <- [1, 2], 4 <- [3]."""
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE courses (course_id INTEGER PRIMARY KEY, name TEXT, description TEXT,
                              prerequisites TEXT);
        CREATE TABLE enrollments (enrollment_id INTEGER PRIMARY KEY, participant_id TEXT,
                                  participant_name TEXT, course_id INTEGER, course_date DATE,
                                  amount REAL, subsidy REAL, credits_used REAL);
        INSERT INTO courses VALUES
            (1, 'C1', '', NULL), (2, 'C2', '', '[]'), (3, 'C3', '', '[1,2]'), (4, 'C4', '', '[3]');
        """
    )
    yield conn
    conn.close()


def _enrol(conn: sqlite3.Connection, eid: int, pid: str, course: int, day: str) -> None:
    conn.execute(
        "INSERT INTO enrollments VALUES (?, ?, ?, ?, ?, 0, 0, 0)", (eid, pid, pid, course, day)
    )


def test_no_prerequisites_never_violates(mem_conn: sqlite3.Connection) -> None:
    _enrol(mem_conn, 1, "P1", 1, "2024-01-01")  # NULL prerequisites
    _enrol(mem_conn, 2, "P1", 2, "2024-01-01")  # empty JSON array
    assert _run_report(mem_conn) == {}


def test_all_prerequisites_completed_earlier_is_ok(mem_conn: sqlite3.Connection) -> None:
    _enrol(mem_conn, 1, "P1", 1, "2024-01-01")
    _enrol(mem_conn, 2, "P1", 2, "2024-02-01")
    _enrol(mem_conn, 3, "P1", 3, "2024-03-01")
    assert _run_report(mem_conn) == {}


def test_reports_only_the_missing_prerequisites(mem_conn: sqlite3.Connection) -> None:
    _enrol(mem_conn, 1, "P1", 1, "2024-01-01")
    _enrol(mem_conn, 2, "P1", 3, "2024-03-01")  # has 1, missing 2
    assert _run_report(mem_conn) == {2: [2]}


def test_prerequisite_taken_later_or_same_day_does_not_count(
    mem_conn: sqlite3.Connection,
) -> None:
    _enrol(mem_conn, 1, "P1", 3, "2024-03-01")
    _enrol(mem_conn, 2, "P1", 1, "2024-03-01")  # same day -> not completed before
    _enrol(mem_conn, 3, "P1", 2, "2024-04-01")  # after -> not completed before
    assert _run_report(mem_conn) == {1: [1, 2]}


def test_other_participants_completions_do_not_count(mem_conn: sqlite3.Connection) -> None:
    _enrol(mem_conn, 1, "P1", 3, "2024-01-01")
    _enrol(mem_conn, 2, "P2", 4, "2024-03-01")  # P1 did course 3, not P2
    assert _run_report(mem_conn) == {1: [1, 2], 2: [3]}


def test_report_on_provided_sample(db_path: Path) -> None:
    run_ingestion(SAMPLE_CSV, db_path, SAMPLE_CONTRACT)
    with closing(sqlite3.connect(db_path)) as conn:  # `with conn` alone doesn't close
        assert _run_report(conn) == {
            10: [2],  # P002 Bob Lee:    CS200 without CS101
            11: [3],  # P005 Edward Goh: CS201 without CS200
            13: [1, 2],  # P008 Henry Teo: CS200 without CS100 & CS101
            28: [4],  # P009 Irene Chua: CS300 without CS201
        }
