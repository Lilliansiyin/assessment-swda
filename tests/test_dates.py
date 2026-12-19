"""Unit tests for contract-driven date parsing (ADR-0002)."""

from datetime import date

import pytest

from cet_ingest.contract import load_contract
from cet_ingest.dates import DateParseError, parse_date, unsupported_directives
from tests.conftest import SAMPLE_CONTRACT

# The accepted layouts come from the shipped contract, so these tests also pin its content.
FORMATS = next(f for f in load_contract(SAMPLE_CONTRACT).schema_ if f.name == "course_date").formats


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2024-01-15", date(2024, 1, 15)),  # ISO 8601
        ("2024/02/01", date(2024, 2, 1)),  # year-first with slashes
        ("15/01/2024", date(2024, 1, 15)),  # day-first with slashes
        ("01-02-2024", date(2024, 2, 1)),  # day-first with dashes (NOT 2 Jan)
        ("01/04/2024", date(2024, 4, 1)),  # ambiguous -> day-first
        ("20 Jan 2024", date(2024, 1, 20)),  # day + abbreviated month name
        ("05 jul 2024", date(2024, 7, 5)),  # month name is case-insensitive
        ("  2024-03-05  ", date(2024, 3, 5)),  # surrounding whitespace tolerated
        ("2024-02-29", date(2024, 2, 29)),  # real leap day
        ("1900-06-10", date(1900, 6, 10)),  # valid date; plausibility is a contract rule
    ],
)
def test_parses_contract_formats(raw: str, expected: date) -> None:
    assert parse_date(raw, FORMATS) == expected


@pytest.mark.parametrize(
    ("raw", "fragment"),
    [
        ("2023-02-29", "not a valid calendar date"),  # 2023 is not a leap year
        ("31/04/2024", "not a valid calendar date"),  # April has 30 days
        ("2024-13-01", "not a valid calendar date"),  # month out of range
        ("not a date", "does not match"),
        ("2024.01.15", "does not match"),  # separator not in the contract
        ("15 Janx 2024", "does not match"),
        ("", "empty"),
        ("   ", "empty"),
    ],
)
def test_rejects_invalid_dates_with_specific_reason(raw: str, fragment: str) -> None:
    with pytest.raises(DateParseError, match=fragment):
        parse_date(raw, FORMATS)


def test_format_order_resolves_ambiguity() -> None:
    # The same value means different dates depending on which layouts the contract lists.
    assert parse_date("01/02/2024", ["%d/%m/%Y"]) == date(2024, 2, 1)
    assert parse_date("01/02/2024", ["%m/%d/%Y"]) == date(2024, 1, 2)


def test_unsupported_directives_are_reported() -> None:
    assert unsupported_directives("%Y-%m-%d") == []
    assert unsupported_directives("%Y-%j %H") == ["%H", "%j"]
