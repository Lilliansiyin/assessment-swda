"""Shared fixtures. Tests never touch data/courses.db directly; they work on a temp copy."""

from __future__ import annotations

import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DB = REPO_ROOT / "data" / "courses.db"
SAMPLE_CSV = REPO_ROOT / "data" / "enrolments.csv"
SAMPLE_CONTRACT = REPO_ROOT / "contracts" / "enrolments.v1.yml"

CSV_HEADER = ",".join(
    [
        "enrollment_id",
        "participant_id",
        "participant_name",
        "course_id",
        "course_date",
        "amount",
        "subsidy",
        "credits_used",
    ]
)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    """A pristine copy of the provided database (courses seeded, enrollments empty)."""
    target = tmp_path / "courses.db"
    shutil.copy(SAMPLE_DB, target)
    # Hermetic: data/courses.db may already contain a previous real ingestion run, so reset
    # the copy to the "as delivered" state (reference courses only, no loaded/audit data).
    # Anything other than the two delivered tables was created by a pipeline run, so drop it
    # generically: a future audit table can't leak state into tests.
    delivered = {"courses", "enrollments"}
    with closing(sqlite3.connect(target)) as conn, conn:
        conn.execute("DELETE FROM enrollments")
        created = [
            name
            for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            if name not in delivered and not name.startswith("sqlite_")
        ]
        for name in created:
            conn.execute(f'DROP TABLE "{name}"')
    return target


@pytest.fixture
def conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    yield connection
    connection.close()


@pytest.fixture
def write_csv(tmp_path: Path):
    """Factory: write CSV body lines (header added automatically) and return the path."""

    def _write(*lines: str, name: str = "submission.csv", header: str = CSV_HEADER) -> Path:
        path = tmp_path / name
        path.write_text("\n".join([header, *lines]) + "\n", encoding="utf-8")
        return path

    return _write
