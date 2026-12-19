"""The SQL rule engine and every rule in the shipped contract."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator

import pytest

from cet_ingest.coercion import coerce_row
from cet_ingest.contract import Contract, ContractError, load_contract
from cet_ingest.rules import StagedRow, evaluate_rules, resolve_params, stage_rows
from tests.conftest import SAMPLE_CONTRACT

CONTRACT = load_contract(SAMPLE_CONTRACT)


def _raw(eid: int, **overrides: str) -> dict[str, str]:
    base = {
        "enrollment_id": str(eid),
        "participant_id": "P001",
        "participant_name": "Alice Tan",
        "course_id": "1",
        "course_date": "2024-01-15",
        "amount": "500",
        "subsidy": "200",
        "credits_used": "300",
    }
    base.update(overrides)
    return base


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE courses (course_id INTEGER PRIMARY KEY)")
    connection.execute(  # target table: the id-reuse rule compares against loaded rows
        "CREATE TABLE enrollments (enrollment_id INTEGER PRIMARY KEY, "
        "participant_id TEXT, course_id INTEGER)"
    )
    connection.executemany("INSERT INTO courses VALUES (?)", [(1,), (2,)])
    yield connection
    connection.close()


def _violations(
    conn: sqlite3.Connection,
    *raw_rows: dict[str, str],
    contract: Contract = CONTRACT,
    overrides: dict[str, str] | None = None,
) -> dict[str, list[tuple[int, str]]]:
    """rule name -> [(enrollment_id, message)] for the given raw rows (line = index + 2)."""
    staged = []
    for i, raw in enumerate(raw_rows):
        values, errors = coerce_row(raw, contract.schema_)
        assert errors == [], errors
        staged.append(StagedRow(line=i + 2, values=values))
    stage_rows(conn, contract, staged)
    result: dict[str, list[tuple[int, str]]] = {}
    for v in evaluate_rules(conn, contract, resolve_params(contract, overrides or {})):
        eid = int(raw_rows[v.line - 2]["enrollment_id"])
        result.setdefault(v.rule, []).append((eid, v.message))
    return result


# --- row-level rules ----------------------------------------------------------------------


def test_clean_rows_have_no_violations(conn: sqlite3.Connection) -> None:
    assert _violations(conn, _raw(1), _raw(2, course_id="2")) == {}


@pytest.mark.parametrize(
    ("overrides", "rule"),
    [
        ({"enrollment_id": "0"}, "positive_ids"),
        ({"amount": "-1", "credits_used": "-201"}, "non_negative_money"),
        ({"course_date": "1999-12-31"}, "course_date_plausible"),
        ({"credits_used": "250"}, "fee_fully_accounted"),
    ],
)
def test_row_rules(conn: sqlite3.Connection, overrides: dict[str, str], rule: str) -> None:
    raw = _raw(7, **overrides)
    assert rule in _violations(conn, raw)


def test_messages_render_raw_values_params_and_formats(conn: sqlite3.Connection) -> None:
    found = _violations(conn, _raw(1, course_date="10/06/1900"), _raw(2, credits_used="250"))
    assert found["course_date_plausible"] == [
        (1, "course_date '10/06/1900' is before the plausibility floor 2000-01-01")
    ]
    assert found["fee_fully_accounted"] == [
        (2, "subsidy + credits_used (200.00 + 250.00) does not equal amount (500.00)")
    ]


def test_fee_rule_tolerates_float_noise(conn: sqlite3.Connection) -> None:
    assert _violations(conn, _raw(1, amount="0.3", subsidy="0.1", credits_used="0.2")) == {}


def test_params_can_be_overridden_and_are_typed(conn: sqlite3.Connection) -> None:
    raw = _raw(1, course_date="2005-01-01")
    found = _violations(conn, raw, overrides={"min_course_date": "2010-01-01"})
    assert "course_date_plausible" in found


def test_unknown_param_override_is_rejected() -> None:
    with pytest.raises(ContractError, match="unknown param"):
        resolve_params(CONTRACT, {"nope": "1"})


def test_numeric_param_override_must_be_numeric() -> None:
    assert resolve_params(CONTRACT, {"amount_tolerance": "0.01"})["amount_tolerance"] == 0.01
    with pytest.raises(ContractError, match="amount_tolerance"):
        resolve_params(CONTRACT, {"amount_tolerance": "abc"})


# --- batch rules --------------------------------------------------------------------------


def test_duplicate_id_keeps_first_occurrence(conn: sqlite3.Connection) -> None:
    found = _violations(conn, _raw(1), _raw(2), _raw(1, participant_id="P009"))
    assert found == {
        "unique_enrollment_id": [(1, "duplicate enrollment_id 1 (first seen on line 2)")]
    }


def test_unknown_course(conn: sqlite3.Connection) -> None:
    found = _violations(conn, _raw(1), _raw(2, course_id="99"))
    assert found["course_exists"] == [(2, "course_id 99 does not exist in courses")]


def test_name_drift_flags_only_deviating_rows(conn: sqlite3.Connection) -> None:
    found = _violations(
        conn,
        _raw(1, participant_id="P006", participant_name="Fiona Wong"),
        _raw(2, participant_id="P006", participant_name="Fiona W"),
        _raw(3, participant_id="P006", participant_name="Fiona Wong"),
    )
    assert found == {
        "participant_name_consistent": [
            (2, "participant P006: name 'Fiona W' differs from usual name 'Fiona Wong'")
        ]
    }


def test_price_outlier_against_unique_mode(conn: sqlite3.Connection) -> None:
    found = _violations(conn, _raw(1), _raw(2), _raw(3, amount="750", credits_used="550"))
    assert found == {
        "course_amount_consistent": [(3, "course 1: amount 750.00 differs from usual 500.00")]
    }


def test_price_outlier_skipped_without_unique_mode(conn: sqlite3.Connection) -> None:
    assert _violations(conn, _raw(1), _raw(2, amount="750", credits_used="550")) == {}


# --- engine guarantees --------------------------------------------------------------------


def _contract_with_rule(**rule: str) -> Contract:
    doc = CONTRACT.model_dump(by_alias=True)
    doc["quality"] = [{"name": "custom", "severity": "error", "message": "m", **rule}]
    return Contract.model_validate(doc)


def test_null_check_result_passes_like_sql_check_constraint(conn: sqlite3.Connection) -> None:
    contract = _contract_with_rule(type="row", check="NULL")
    assert _violations(conn, _raw(1), contract=contract) == {}


@pytest.mark.parametrize(
    "query",
    [
        "DELETE FROM courses",
        "SELECT _line FROM staging; DROP TABLE courses",
        "UPDATE courses SET course_id = 0 RETURNING course_id AS _line",
    ],
)
def test_rule_sql_cannot_modify_data(conn: sqlite3.Connection, query: str) -> None:
    contract = _contract_with_rule(type="batch", query=query)
    with pytest.raises(ContractError, match="custom"):
        _violations(conn, _raw(1), contract=contract)
    assert conn.execute("SELECT count(*) FROM courses").fetchone()[0] == 2


def test_batch_query_must_return_line_column(conn: sqlite3.Connection) -> None:
    contract = _contract_with_rule(type="batch", query="SELECT enrollment_id FROM staging")
    with pytest.raises(ContractError, match="_line"):
        _violations(conn, _raw(1), contract=contract)


def test_message_with_unknown_placeholder_is_a_contract_error(conn: sqlite3.Connection) -> None:
    doc = CONTRACT.model_dump(by_alias=True)
    doc["quality"] = [
        {"name": "custom", "type": "row", "severity": "error", "check": "0", "message": "{nope}"}
    ]
    with pytest.raises(ContractError, match="nope"):
        _violations(conn, _raw(1), contract=Contract.model_validate(doc))


def test_sql_syntax_error_names_the_rule(conn: sqlite3.Connection) -> None:
    contract = _contract_with_rule(type="row", check="amount >>> 1")
    with pytest.raises(ContractError, match="rule 'custom'"):
        _violations(conn, _raw(1), contract=contract)
