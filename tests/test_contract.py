"""Loading and validating the YAML data contract (the "contract of the contract")."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from cet_ingest.contract import ContractError, load_contract
from tests.conftest import SAMPLE_CONTRACT


def _write(tmp_path: Path, doc: dict) -> Path:
    path = tmp_path / "contract.yml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return path


def _minimal() -> dict:
    """Smallest valid contract; tests mutate one aspect at a time."""
    return {
        "apiVersion": "v1",
        "kind": "DataContract",
        "id": "test",
        "version": "1.1.0",
        "target": {"table": "t", "key": ["id"]},
        "schema": [
            {"name": "id", "logicalType": "integer", "required": True},
            {"name": "d", "logicalType": "date", "formats": ["%Y-%m-%d"]},
        ],
        "quality": [
            {"name": "r1", "type": "row", "severity": "error", "check": "id > 0", "message": "x"}
        ],
    }


# --- the shipped contract -----------------------------------------------------------------


def test_shipped_contract_loads() -> None:
    contract = load_contract(SAMPLE_CONTRACT)

    assert contract.target.table == "enrollments"
    assert contract.target.key == ["enrollment_id"]
    assert contract.field_names == (
        "enrollment_id",
        "participant_id",
        "participant_name",
        "course_id",
        "course_date",
        "amount",
        "subsidy",
        "credits_used",
    )
    assert {r.name for r in contract.quality if r.severity == "warning"} == {
        "participant_name_consistent",
        "course_amount_consistent",
    }
    assert contract.params["min_course_date"] == "2000-01-01"


def test_minimal_contract_loads(tmp_path: Path) -> None:
    contract = load_contract(_write(tmp_path, _minimal()))
    assert contract.quality[0].title == "r1"  # title defaults to name


# --- invalid contracts fail fast with a clear message -------------------------------------


def _mutate(doc: dict, path: str, value) -> dict:
    """Set a dotted path like 'quality.0.query' (list indices allowed)."""
    *parents, leaf = path.split(".")
    node = doc
    for part in parents:
        node = node[int(part)] if part.isdigit() else node[part]
    if leaf.isdigit():
        node[int(leaf)] = value
    else:
        node[leaf] = value
    return doc


@pytest.mark.parametrize(
    ("path", "value", "error_fragment"),
    [
        ("quality.0.severity", "fatal", "severity"),
        ("quality.0.query", "SELECT 1", "exactly one of"),  # row rule with check AND query
        ("quality.0.type", "batch", "exactly one of"),  # batch rule needs query, not check
        ("schema.1.formats", [], "formats"),  # date without formats
        ("schema.1.formats", ["%Y-%j"], "unsupported date directive"),
        ("schema.0.name", "id; DROP TABLE x", "identifier"),
        ("schema.0.logicalType", "uuid", "logicalType"),
        ("target.key", ["missing"], "target.key"),
        ("target.table", "bad name", "identifier"),
        ("params", {"id": 1}, "collide"),
        ("unexpected_top_level_key", 1, "unexpected_top_level_key"),
    ],
)
def test_invalid_contract_is_rejected(
    tmp_path: Path, path: str, value: object, error_fragment: str
) -> None:
    doc = _mutate(_minimal(), path, value)
    with pytest.raises(ContractError, match=error_fragment):
        load_contract(_write(tmp_path, doc))


def test_duplicate_rule_names_are_rejected(tmp_path: Path) -> None:
    doc = _minimal()
    doc["quality"].append(dict(doc["quality"][0]))
    with pytest.raises(ContractError, match="duplicate rule name"):
        load_contract(_write(tmp_path, doc))


def test_missing_file_and_bad_yaml_raise_contract_error(tmp_path: Path) -> None:
    with pytest.raises(ContractError, match="not found"):
        load_contract(tmp_path / "nope.yml")
    bad = tmp_path / "bad.yml"
    bad.write_text("schema: [unclosed", encoding="utf-8")
    with pytest.raises(ContractError, match="YAML"):
        load_contract(bad)


def test_contract_summary_cli(capsys: pytest.CaptureFixture, tmp_path: Path) -> None:
    from cet_ingest.contract import main

    assert main([str(SAMPLE_CONTRACT)]) == 0
    out = capsys.readouterr().out
    assert "cet-enrolments v1.1.0 -> enrollments" in out
    assert "warning  batch  participant_name_consistent" in out

    assert main([str(tmp_path / "nope.yml")]) == 2
    assert "not found" in capsys.readouterr().err
