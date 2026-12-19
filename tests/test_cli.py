"""Smoke tests for the command-line entry point."""

import re
from pathlib import Path

import pytest

from cet_ingest.cli import main
from tests.conftest import SAMPLE_CONTRACT, SAMPLE_CSV


def _args(db_path: Path, csv: Path | str = SAMPLE_CSV, *extra: str) -> list[str]:
    return ["--csv", str(csv), "--db", str(db_path), "--contract", str(SAMPLE_CONTRACT), *extra]


def test_cli_prints_summary_and_exits_zero(db_path: Path, capsys: pytest.CaptureFixture) -> None:
    exit_code = main(_args(db_path))
    out = capsys.readouterr().out

    assert exit_code == 0
    assert re.search(r"Rows read\s+34", out)
    assert re.search(r"Loaded\s+32", out)
    assert re.search(r"Rejected\s+2", out)
    assert re.search(r"Warnings\s+4", out)
    assert "line 22" in out  # enrollment 21 (2023-02-29) is on CSV line 22
    assert re.search(r"Run id\s+[0-9a-f]{32}", out)


def test_cli_output_is_grouped_and_readable(db_path: Path, capsys: pytest.CaptureFixture) -> None:
    main(_args(db_path))
    out = capsys.readouterr().out

    # Sections appear in a fixed, scannable order.
    assert out.index("Rejected rows") < out.index("Warnings (")
    # Reasons read as plain English.
    assert "Value error" not in out
    assert "'2023-02-29' is not a valid calendar date" in out
    # Warnings carry a short human label, not just the machine check name.
    assert "Name drift" in out and "Price outlier" in out
    # Stays readable in a ~100-column terminal.
    assert max(len(line) for line in out.splitlines()) <= 100


def test_cli_strict_mode_exits_nonzero_when_rows_rejected(db_path: Path) -> None:
    assert main(_args(db_path, SAMPLE_CSV, "--strict")) == 1


def test_cli_header_error_exits_with_code_2(db_path: Path, write_csv) -> None:
    bad = write_csv("1,2,3", header="a,b,c")
    assert main(_args(db_path, bad)) == 2


def test_cli_missing_csv_exits_with_code_2_without_traceback(
    db_path: Path, capsys: pytest.CaptureFixture
) -> None:
    assert main(_args(db_path, "does-not-exist.csv")) == 2
    assert "does-not-exist.csv" in capsys.readouterr().err


def test_cli_param_override(db_path: Path, write_csv) -> None:
    csv = write_csv("1,P001,Alice Tan,1,2005-01-01,500,200,300")
    base = _args(db_path, csv, "--strict")
    assert main(base) == 0
    assert main([*base, "--param", "min_course_date=2010-01-01"]) == 1


def test_cli_invalid_contract_exits_with_code_2(
    db_path: Path, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    bad = tmp_path / "bad.yml"
    bad.write_text("kind: DataContract\n", encoding="utf-8")
    assert main(["--csv", str(SAMPLE_CSV), "--db", str(db_path), "--contract", str(bad)]) == 2
    assert "invalid contract" in capsys.readouterr().err


def test_cli_non_sqlite_db_exits_with_code_2(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    junk = tmp_path / "junk.db"
    junk.write_text("not a database", encoding="utf-8")
    assert main(_args(junk)) == 2
    assert "ERROR" in capsys.readouterr().err
