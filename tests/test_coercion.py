"""Schema-level parsing: raw CSV strings -> typed values, driven by the contract's schema."""

from __future__ import annotations

import pytest

from cet_ingest.coercion import coerce_row
from cet_ingest.contract import load_contract
from tests.conftest import SAMPLE_CONTRACT

SCHEMA = load_contract(SAMPLE_CONTRACT).schema_


def _row(**overrides: str) -> dict[str, str]:
    base = {
        "enrollment_id": "1",
        "participant_id": "P001",
        "participant_name": "Alice Tan",
        "course_id": "1",
        "course_date": "15/01/2024",
        "amount": "500.00",
        "subsidy": "200.00",
        "credits_used": "300.00",
    }
    base.update(overrides)
    return base


def test_valid_row_is_typed_and_keeps_raw_values() -> None:
    values, errors = coerce_row(_row(participant_name="  Alice Tan "), SCHEMA)

    assert errors == []
    assert values["enrollment_id"] == 1
    assert values["course_date"] == "2024-01-15"  # ISO text: sorts and compares in SQL
    assert values["course_date__raw"] == "15/01/2024"
    assert values["amount"] == 500.0
    assert values["participant_name"] == "Alice Tan"  # whitespace trimmed


@pytest.mark.parametrize(
    ("field", "bad_value", "fragment"),
    [
        ("enrollment_id", "abc", "'abc' is not an integer"),
        ("enrollment_id", "1.5", "'1.5' is not an integer"),
        ("amount", "abc", "'abc' is not a number"),
        ("amount", "nan", "'nan' is not a number"),
        ("participant_id", "   ", "is required"),
        ("course_date", "2023-02-29", "'2023-02-29' is not a valid calendar date"),
        ("course_date", "", "is required"),
    ],
)
def test_type_errors_are_reported_per_field(field: str, bad_value: str, fragment: str) -> None:
    values, errors = coerce_row(_row(**{field: bad_value}), SCHEMA)
    assert errors == [f"{field}: {fragment}"]
    assert values[field] is None


def test_all_field_errors_are_collected() -> None:
    _, errors = coerce_row(_row(enrollment_id="abc", course_date="not-a-date"), SCHEMA)
    assert [e.split(":")[0] for e in errors] == ["enrollment_id", "course_date"]
